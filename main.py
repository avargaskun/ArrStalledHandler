import sqlite3
import requests
import config
from datetime import datetime, timezone
from dotenv import load_dotenv
import time
import logging
import signal
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

DB_FILE = config.DEFAULT_DB_FILE

def initialize_database(db_file=DB_FILE):
    """Initialize the SQLite database for tracking stalled downloads."""
    conn = sqlite3.connect(db_file)
    cursor = conn.cursor()

    # Create the table with the new schema
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS stalled_downloads (
            download_id TEXT,
            first_detected TIMESTAMP NOT NULL,
            arr_service TEXT NOT NULL,
            PRIMARY KEY (download_id, arr_service)
        )
    """)

    conn.commit()
    conn.close()

def get_stalled_downloads_from_db(arr_service, db_file=DB_FILE):
    """Retrieve stalled downloads for a specific service from the database."""
    conn = sqlite3.connect(db_file)
    cursor = conn.cursor()

    # Fetch all records for the specific service
    cursor.execute("SELECT download_id, first_detected FROM stalled_downloads WHERE arr_service = ?", (arr_service,))
    rows = cursor.fetchall()
    conn.close()

    # Convert download_id to string and timestamps to datetime
    return {str(row[0]): datetime.fromisoformat(row[1]) for row in rows}

def add_stalled_download_to_db(download_id, first_detected, arr_service, db_file=DB_FILE):
    """Add a stalled download to the database if it does not already exist."""
    conn = sqlite3.connect(db_file)
    cursor = conn.cursor()

    # Insert only if the (download_id, arr_service) pair does not already exist
    cursor.execute("""
        INSERT OR IGNORE INTO stalled_downloads (download_id, first_detected, arr_service)
        VALUES (?, ?, ?)
    """, (str(download_id), first_detected.isoformat(), arr_service))

    added = cursor.rowcount > 0
    conn.commit()
    conn.close()

    return added

def remove_stalled_download_from_db(download_id, arr_service, db_file=DB_FILE):
    """Remove a stalled download entry from the database."""
    conn = sqlite3.connect(db_file)
    cursor = conn.cursor()

    # Delete the record for the specific service
    cursor.execute("DELETE FROM stalled_downloads WHERE download_id = ? AND arr_service = ?", (str(download_id), arr_service))

    conn.commit()
    conn.close()

def prune_orphaned_services(db_file, configured_names):
    """Delete tracking rows whose arr_service no longer matches a configured instance."""
    names = list(configured_names)
    conn = sqlite3.connect(db_file)
    cursor = conn.cursor()

    if names:
        placeholders = ",".join("?" for _ in names)
        cursor.execute(f"DELETE FROM stalled_downloads WHERE arr_service NOT IN ({placeholders})", names)
    else:
        cursor.execute("DELETE FROM stalled_downloads")

    deleted = cursor.rowcount
    conn.commit()
    conn.close()

    if deleted > 0:
        logging.info(f"Pruned {deleted} tracking row(s) for services no longer configured.")

    return deleted

def reconcile_tracked_downloads(arr_service, seen_ids, db_file=DB_FILE):
    """Drop tracking rows for downloads no longer observed in a stalled state.

    Every tracked row absent from seen_ids belongs to a download that recovered or
    left the queue, so its first_detected must not survive into a future stall.
    """
    conn = sqlite3.connect(db_file)
    cursor = conn.cursor()

    cursor.execute("SELECT download_id FROM stalled_downloads WHERE arr_service = ?", (arr_service,))
    stale = {str(row[0]) for row in cursor.fetchall()} - {str(i) for i in seen_ids}

    if stale:
        # executemany, never a single IN (...): stale is unbounded and would blow SQLITE_MAX_VARIABLE_NUMBER
        cursor.executemany(
            "DELETE FROM stalled_downloads WHERE arr_service = ? AND download_id = ?",
            [(arr_service, download_id) for download_id in stale],
        )
        conn.commit()

    conn.close()

    if stale:
        logging.info(f"Stopped tracking {len(stale)} recovered download(s) in {arr_service}.")
        logging.debug(f"No longer stalled in {arr_service}: {sorted(stale)}")

    return len(stale)

def query_api(url, headers, params=None):
    """Query an API endpoint and return the JSON response."""
    try:
        response = requests.get(url, headers=headers, params=params)
        response.raise_for_status()
        return response.json()
    except requests.RequestException as e:
        logging.error(f"API Request Error: {e}")
        return None

def post_api(url, headers, data=None):
    try:
        response = requests.post(url, headers=headers, json=data)
        response.raise_for_status()
        logging.debug(f"Successfully performed POST action on {url} with data {data}.")
    except requests.RequestException as e:
        logging.error(f"API POST Error: {e}")

def delete_api(url, headers, params=None):
    """Return the HTTP status code, or None when no response was received."""
    try:
        response = requests.delete(url, headers=headers, params=params)
    except requests.RequestException as e:
        logging.error(f"API DELETE Error: {e}")
        return None
    logging.debug(f"DELETE on {url} with params {params} returned {response.status_code}.")
    return response.status_code

class QbitClient:
    """qBittorrent Web API client owning its session, login and tag lookups."""

    def __init__(self, url, username=None, password=None):
        self.url = url
        self.username = username
        self.password = password
        self.session = None
        self.cookies = None

    def login(self):
        self.cookies = None
        try:
            self.session = requests.Session()
            login_data = {'username': self.username, 'password': self.password}
            response = self.session.post(f"{self.url}/api/v2/auth/login", data=login_data)
            response.raise_for_status()

            if response.text.strip().lower() in ('ok.', ''):  # '' = WebUI auth bypass (whitelisted subnet) returns 204
                self.cookies = self.session.cookies
                logging.info("Successfully logged into qBittorrent")
                return True

            logging.error(f"qBittorrent login failed: {response.text}")
            return False

        except requests.RequestException as e:
            logging.error(f"qBittorrent login error: {e}")
            return False

    def get_tags(self, info_hash):
        """Return the torrent's tags, [] when there is no hash to look up or qBittorrent
        doesn't know it, None on failure."""
        if not info_hash:
            return []

        # An auth-bypass login yields an empty cookie jar, so identity — not truthiness — decides.
        if self.session is None or self.cookies is None:
            if not self.login():
                return None

        info_url = f"{self.url}/api/v2/torrents/info"
        params = {'hashes': info_hash.lower()}

        try:
            response = self.session.get(info_url, params=params, cookies=self.cookies)

            if response.status_code == 403:
                logging.info("qBittorrent session expired, re-logging in...")
                if not self.login():
                    return None
                response = self.session.get(info_url, params=params, cookies=self.cookies)

            if not response.ok:
                logging.debug(f"qBittorrent request failed with {response.status_code}")
                return None

            info_data = response.json()
            if not info_data:
                return []

            tags = info_data[0].get('tags', '')
            return tags.split(', ') if tags else []

        except requests.RequestException as e:
            logging.error(f"Error getting torrent info from qBittorrent: {e}")
            return None

SKIP_ITEM = object()
LOOKUP_FAILED = object()

_MISSING_CLIENT_WARNED = set()

def qbittorrent_client_names(app):
    """Lowercased names of the *arr's qBittorrent download clients, or LOOKUP_FAILED.

    Never returns None: "the lookup failed" must not be confusable with the None that
    resolve_qbittorrent_clients uses for "no lookup was needed".
    """
    url = f"{app.url}/api/{app.api_version}/downloadclient"
    clients = query_api(url, {"X-Api-Key": app.api_key})
    if not isinstance(clients, list):
        return LOOKUP_FAILED
    return {client["name"].lower() for client in clients
            if isinstance(client, dict) and client.get("name")
            and (client.get("implementation") or "").lower() == "qbittorrent"}

def resolve_qbittorrent_clients(app, qbit, watchers):
    """Look up the qBittorrent client names, but only when a tagged watcher could use them.

    Returns None when the lookup is unnecessary, LOOKUP_FAILED when it did not succeed.
    """
    if qbit is None or not any(watcher.tags for watcher in watchers):
        return None

    names = qbittorrent_client_names(app)
    if names is LOOKUP_FAILED:
        logging.warning(
            f"Could not list the download clients of {app.name}; its downloads that need "
            "tag matching are skipped this cycle and retried on the next run."
        )
        return LOOKUP_FAILED

    # A static misconfiguration, so warn once per instance rather than every cycle.
    if not names:
        if app.name not in _MISSING_CLIENT_WARNED:
            _MISSING_CLIENT_WARNED.add(app.name)
            logging.warning(
                f"No qBittorrent download client is configured in {app.name}; "
                "tagged watchers can never match its downloads."
            )
    else:
        _MISSING_CLIENT_WARNED.discard(app.name)
    return names

def _uses_qbittorrent(item, qbit_clients):
    """Whether the queue item's download client is one of the *arr's qBittorrent clients."""
    return (item.get('downloadClient') or '').lower() in qbit_clients

def _item_progress(item):
    """Percent downloaded from the *arr's size/sizeleft, or None when unreadable."""
    size = item.get("size")
    sizeleft = item.get("sizeleft")
    if (not isinstance(size, (int, float)) or isinstance(size, bool)
            or not isinstance(sizeleft, (int, float)) or isinstance(sizeleft, bool)):
        return None
    if size <= 0:
        return 0.0
    return max(0.0, min(100.0, (size - sizeleft) / size * 100.0))

def match_watcher(item, watchers, qbit, qbit_clients):
    """Return the first watcher matching the queue item, or SKIP_ITEM when tags or progress can't be resolved."""
    item_tags = None
    progress = _item_progress(item)

    for watcher in watchers:
        if watcher.min_progress is not None or watcher.max_progress is not None:
            if progress is None:
                logging.warning(
                    f"Could not read size/sizeleft for '{item.get('title')}'; "
                    "skipping it this cycle."
                )
                return SKIP_ITEM
            if watcher.min_progress is not None and progress < watcher.min_progress:
                continue
            if watcher.max_progress is not None and progress > watcher.max_progress:
                continue

        if not watcher.tags:
            return watcher

        if qbit_clients is LOOKUP_FAILED:
            logging.debug(
                f"Skipping '{item.get('title')}' this cycle: "
                f"{item.get('downloadClient')!r} could not be identified as a download client."
            )
            return SKIP_ITEM

        if qbit is None or qbit_clients is None or not _uses_qbittorrent(item, qbit_clients):
            continue  # tagged watchers can never match an item we cannot look up

        if item_tags is None:
            item_tags = qbit.get_tags(item.get('downloadId'))
            if item_tags is None:
                logging.warning(
                    f"Could not get torrent tags for '{item.get('title')}' "
                    f"(hash: {item.get('downloadId')}); skipping it this cycle."
                )
                return SKIP_ITEM

        if {tag.lower() for tag in watcher.tags} & {tag.lower() for tag in item_tags}:
            return watcher

    return SKIP_ITEM

def _process_queue_item(cfg, app, qbit, item, tracked, qbit_clients, kind="stalled"):
    """Evaluate one queue item against the watchers; return (item, watcher) when it is
    due for action, else None."""
    download_id = str(item["id"])

    watcher = match_watcher(item, cfg.watchers, qbit, qbit_clients)
    if watcher is SKIP_ITEM:
        return None

    if watcher.action is config.QueueItemDisposition.IGNORE:
        logging.debug(
            f"Ignoring download ID {download_id} in {app.name} (watcher '{watcher.name}')."
        )
        return None

    if download_id in tracked:
        first_detected = tracked[download_id]
        elapsed_time = (datetime.now(timezone.utc) - first_detected).total_seconds()

        logging.debug(f"Download ID {download_id} first detected: {first_detected}, elapsed: {elapsed_time} seconds.")
        if elapsed_time > watcher.stalled_timeout:
            logging.info(f"Handling {kind} download ID {download_id} in {app.name} (elapsed time: {elapsed_time} seconds).")
            return item, watcher
        else:
            logging.info(f"{kind.capitalize()} download ID {download_id} in {app.name} is within timeout period ({elapsed_time} seconds).")
    else:
        add_stalled_download_to_db(download_id, datetime.now(timezone.utc), app.name, db_file=cfg.db_file)
        logging.info(f"Adding {kind} download ID {download_id} in {app.name} to the database.")

    return None

def detect_stuck_metadata_downloads(cfg, app, qbit):
    """Detect downloads stuck at 'Downloading Metadata' and apply the watcher timeout logic.

    Returns the set of queue-item IDs observed stuck this cycle, or None when the queue
    read failed and the view of the queue is therefore incomplete. A disabled feature
    contributes no stalled downloads, which is a complete statement, so it returns set().
    """
    if not cfg.count_metadata_as_stalled:
        logging.debug(f"Skipping 'Downloading Metadata' detection for {app.name} (disabled).")
        return set()

    # Query parameters for metadata detection
    params = {
        "protocol": "torrent",
        "status": "queued",  # Only look for queued downloads
        "includeEpisode": "true" if app.type == "sonarr" else "false"
    }

    logging.info(f"Checking for stuck downloads ('Downloading Metadata') in {app.name}...")
    headers = {"X-Api-Key": app.api_key}
    queue_url = f"{app.url}/api/{app.api_version}/queue"
    metadata_records = query_api_paginated(queue_url, headers, params, page_size=50)

    if metadata_records is None:
        logging.warning(f"Could not read the queue of {app.name}; "
                        "skipping this cycle and keeping its tracking timers.")
        return None

    if not metadata_records:
        logging.info(f"No stuck downloads detected in {app.name}.")
        return set()

    tracked = get_stalled_downloads_from_db(app.name, db_file=cfg.db_file)
    qbit_clients = resolve_qbittorrent_clients(app, qbit, cfg.watchers)

    seen = set()
    ready = []
    for item in metadata_records:
        if (item.get("errorMessage") or "").lower() == "qbittorrent is downloading metadata":
            seen.add(str(item["id"]))
            due = _process_queue_item(cfg, app, qbit, item, tracked, qbit_clients,
                                      kind="stuck metadata")
            if due is not None:
                ready.append(due)
    _action_ready_downloads(cfg, app, ready)
    return seen

def query_api_paginated(base_url, headers, params=None, page_size=50):
    """Query an API endpoint with pagination to retrieve all records.

    Returns None when any page failed, was malformed, or came up short of the reported
    total — a partial view must never be mistaken for a complete one — [] when the
    endpoint is genuinely empty, and the full record list otherwise.
    """
    all_records = []
    page = 1  # Start with the first page
    total_records = None  # Will be set from the API response

    while True:
        paginated_params = params.copy() if params else {}
        paginated_params.update({"page": page, "pageSize": page_size})

        logging.debug(f"Fetching page {page} with params: {paginated_params}")
        response = query_api(base_url, headers, paginated_params)

        if response is None:
            logging.error(f"API returned None for page {page}. Exiting pagination.")
            return None

        if not isinstance(response, dict) or "records" not in response:
            logging.error(f"Unexpected response from API: {response}")
            return None

        # Fetch the records and total number of records
        records = response.get("records", [])
        total_records = response.get("totalRecords", total_records)

        logging.debug(f"Page {page}: Retrieved {len(records)} records. Total so far: {len(all_records)} / {total_records}")

        if not records:
            if total_records and len(all_records) < total_records:
                logging.error(f"API reported {total_records} records but delivered {len(all_records)}; "
                              "treating the read as incomplete.")
                return None
            logging.debug(f"No more records found on page {page}. Completed pagination.")
            break

        all_records.extend(records)

        # Exit if we have all records
        if total_records and len(all_records) >= total_records:
            logging.debug(f"Fetched all {total_records} records. Exiting pagination.")
            break

        # Move to the next page
        page += 1

    return all_records

def perform_action(app, download_id, movie_id, episode_ids, action, skip_delete=False):
    """Apply a QueueItemDisposition to a queue item, optionally triggering a re-search.

    Returns True when the disposition is applied (or moot), False when it must be retried.
    """
    if action is config.QueueItemDisposition.IGNORE:
        raise ValueError("IGNORE items are skipped before reaching perform_action")

    headers = {"X-Api-Key": app.api_key}
    if skip_delete:
        logging.debug(f"Queue record {download_id} shares an already-actioned download; skipping DELETE.")
    else:
        action_url = f"{app.url}/api/{app.api_version}/queue/{download_id}"
        logging.info(f"Performing action: {action.name} (ID: {download_id}) in {app.name}...")
        status = delete_api(action_url, headers, action.as_params())
        if status == 404:
            logging.info(f"Queue item {download_id} in {app.name} was already removed; nothing to delete.")
        elif status is None or status >= 400:
            detail = f" (HTTP {status})" if status is not None else ""
            logging.error(f"Failed to apply {action.name} to queue item {download_id} "
                          f"in {app.name}{detail}; will retry next cycle.")
            return False

    if not action.triggers_search or not app.force_search:
        return True

    command_url = f"{app.url}/api/{app.api_version}/command"
    if app.type == "sonarr" and episode_ids:
        data = {"name": "EpisodeSearch", "episodeIds": episode_ids}
        logging.info(f"Triggering search for Episodes {episode_ids} in {app.name} using Command API...")
        post_api(command_url, headers, data)
    elif app.type == "radarr" and movie_id:
        data = {"name": "MoviesSearch", "movieIds": [movie_id]}
        logging.info(f"Triggering search for Movie ID {movie_id} in {app.name} using Command API...")
        post_api(command_url, headers, data)
    elif app.type in ("lidarr", "readarr"):
        logging.debug(f"Explicit search is not supported for {app.type}; skipping search for download ID {download_id}.")
    else:
        logging.warning(f"No valid IDs found for download ID {download_id} in {app.name}, skipping search.")

    return True

def _action_ready_downloads(cfg, app, ready):
    """Action due queue records grouped by download: one DELETE per download, per-record
    searches and row removal only after the download's disposition succeeded."""
    groups = {}
    for item, watcher in ready:
        key = item.get("downloadId") or ("record", str(item["id"]))
        groups.setdefault(key, []).append((item, watcher))

    for members in groups.values():
        for index, (item, watcher) in enumerate(members):
            download_id = str(item["id"])
            movie_id = item.get("movieId") if app.type == "radarr" else None
            episode_ids = [item["episodeId"]] if app.type == "sonarr" and "episodeId" in item else None
            if index == 0:
                if not perform_action(app, download_id, movie_id, episode_ids, watcher.action):
                    break  # retain every member's row; the whole group retries next cycle
            else:
                perform_action(app, download_id, movie_id, episode_ids, watcher.action,
                               skip_delete=True)
            remove_stalled_download_from_db(download_id, app.name, db_file=cfg.db_file)

def handle_stalled_downloads(cfg, app, qbit):
    """
    Handle downloads that are stalled (status=warning).

    Returns the set of queue-item IDs observed stalled this cycle, or None when the
    queue read failed and the view of the queue is therefore incomplete.
    """
    logging.info(f"Checking stalled downloads in {app.name}...")

    # Query parameters for stalled detection
    params = {
        "protocol": "torrent",
        "status": "warning",  # Only look for stalled downloads
        "includeEpisode": "true" if app.type == "sonarr" else "false"
    }

    headers = {"X-Api-Key": app.api_key}
    queue_url = f"{app.url}/api/{app.api_version}/queue"
    queue_records = query_api_paginated(queue_url, headers, params, page_size=50)

    if queue_records is None:
        logging.warning(f"Could not read the queue of {app.name}; "
                        "skipping this cycle and keeping its tracking timers.")
        return None

    if not queue_records:
        logging.info(f"No stalled downloads found in {app.name}.")
        return set()

    tracked = get_stalled_downloads_from_db(app.name, db_file=cfg.db_file)
    qbit_clients = resolve_qbittorrent_clients(app, qbit, cfg.watchers)
    seen = set()
    ready = []
    for item in queue_records:
        if (item.get("errorMessage") or "").lower() == "the download is stalled with no connections":
            seen.add(str(item["id"]))
            due = _process_queue_item(cfg, app, qbit, item, tracked, qbit_clients)
            if due is not None:
                ready.append(due)
    _action_ready_downloads(cfg, app, ready)
    return seen

# --- Health Check Server Logic ---
class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == '/ping':
            self.send_response(200)
            self.send_header('Content-type', 'text/plain')
            self.end_headers()
            self.wfile.write(b'OK')
        else:
            self.send_response(404)
            self.end_headers()
    
    # Silence console logs for health checks to keep logs clean
    def log_message(self, format, *args):
        return

def start_health_server(port):
    try:
        server = HTTPServer(('0.0.0.0', port), HealthCheckHandler)
        logging.info(f"Health check server listening on port {port}")
        server.serve_forever()
    except Exception as e:
        logging.error(f"Failed to start health check server: {e}")
# ---------------------------------

def _exit_on_sigterm(signum, frame):
    # As PID 1 in a container, an unhandled SIGTERM is ignored and docker stop has to SIGKILL us.
    logging.info("Received SIGTERM, shutting down.")
    raise SystemExit(0)

def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[logging.StreamHandler()]
    )

    load_dotenv()
    signal.signal(signal.SIGTERM, _exit_on_sigterm)

    cfg = config.load_config()
    if cfg.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    if cfg.health_enabled:
        threading.Thread(target=start_health_server, args=(cfg.health_port,), daemon=True).start()

    initialize_database(cfg.db_file)
    prune_orphaned_services(cfg.db_file, [app.name for app in cfg.arr_apps])
    qbit = QbitClient(
        cfg.downloader.url, cfg.downloader.username, cfg.downloader.password
    ) if cfg.downloader else None

    try:
        while True:
            for app in cfg.arr_apps:
                stalled_seen = handle_stalled_downloads(cfg, app, qbit)
                metadata_seen = detect_stuck_metadata_downloads(cfg, app, qbit)

                if stalled_seen is None or metadata_seen is None:
                    logging.debug(f"Incomplete queue view for {app.name}; keeping all tracking timers.")
                else:
                    reconcile_tracked_downloads(app.name, stalled_seen | metadata_seen, db_file=cfg.db_file)

            logging.info(f"Script execution completed. Sleeping for {cfg.run_interval} seconds...")
            time.sleep(cfg.run_interval)
    except KeyboardInterrupt:
        logging.info("Script terminated by user.")
    except Exception as e:
        logging.exception(f"An error occurred: {e}")

if __name__ == "__main__":
    main()