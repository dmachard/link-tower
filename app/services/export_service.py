import os
import sys
import asyncio
import json
import re
import gzip
import subprocess
import shutil
from datetime import datetime, timezone
from typing import Optional

from releascenify import parse_filename
from app.core.config import settings
from app.db.database import get_db_ctx
from app.db.models import DownloadLink
from sqlalchemy import select
from sqlalchemy.orm import selectinload
import logging

logger = logging.getLogger(__name__)

def clean_filename(filename):
    if not filename:
        return ""
    
    # Remove darkino prefix
    filename = re.sub(r'^darkino\.com-\d+-\s*', '', filename, flags=re.IGNORECASE)
    
    # Remove trailing size suffixes (e.g., " – 2.0 GB", " - 1.5 Go", " - 800 MB")
    filename = re.sub(r'\s*[–-—]\s*\d+(?:\.\d+)?\s*(?:GB|MB|KB|Go|Mo|Ko|G|M|K)\b.*$', '', filename, flags=re.IGNORECASE)
    
    sites_pattern = r'(wawacity|zone-telechargement|loadix)'
    
    # Prefix tags
    filename = re.sub(r'^' + sites_pattern + r'\.[a-z0-9-]+\s*[-_]\s*', '', filename, flags=re.IGNORECASE)
    filename = re.sub(r'^www\.' + sites_pattern + r'\.[a-z0-9-]+\s*[-_]\s*', '', filename, flags=re.IGNORECASE)
    filename = re.sub(r'^\[\s*(www\.)?' + sites_pattern + r'\.[a-z0-9-]+\s*\]\s*', '', filename, flags=re.IGNORECASE)
    
    # Brackets anywhere
    filename = re.sub(r'\[\s*(www\.)?' + sites_pattern + r'\.[a-z0-9-]+\s*\]', '', filename, flags=re.IGNORECASE)
    
    ext_lookahead = r'(?=\.(?:mkv|mp4|avi|ts|m4v|wmv|mov|iso|rar|zip)$|$)'
    
    # Suffix tags (hyphen or underscore followed by site name and tld)
    filename = re.sub(r'[-_]\s*(www\.)?' + sites_pattern + r'\.[a-z]{2,20}\b' + ext_lookahead, '', filename, flags=re.IGNORECASE)
    
    # Suffix tags with dot (e.g. .Loadix.fun before extension or end of string)
    filename = re.sub(r'\.(www\.)?' + sites_pattern + r'\.[a-z]{2,20}\b' + ext_lookahead, '', filename, flags=re.IGNORECASE)
    
    # Standard site names without TLD
    filename = re.sub(r'[-_]\s*(wawacity|zone-telechargement|loadix)\b' + ext_lookahead, '', filename, flags=re.IGNORECASE)

    # General cleanup
    filename = re.sub(r'\.+', '.', filename)
    filename = re.sub(r'_+', '_', filename)
    filename = re.sub(r'\.-', '-', filename)
    filename = re.sub(r'-\.', '-', filename)
    
    filename = filename.strip('. _-')
    
    # Nettoyage final de sécurité
    filename = re.sub(r'[-_.]?(wawacity|zone-telechargement|loadix)[-_.]?', '.', filename, flags=re.IGNORECASE)
    filename = re.sub(r'\.+', '.', filename)
    filename = filename.strip('. _-')
    
    return filename

def run_git_cmd(args, cwd):
    res = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
    if res.returncode != 0:
        raise Exception(f"Git command {' '.join(args)} failed: {res.stderr.strip()}")
    return res.stdout.strip()

def check_needs_push(clone_dir: str, branch: str) -> bool:
    try:
        run_git_cmd(["git", "rev-parse", "--verify", f"origin/{branch}"], cwd=clone_dir)
    except Exception:
        # Remote branch doesn't exist, we must push to create it
        return True
    try:
        log_out = run_git_cmd(["git", "log", f"origin/{branch}..{branch}", "--oneline"], cwd=clone_dir)
        return bool(log_out.strip())
    except Exception:
        return True

def get_authenticated_url(repo_url, username, token):
    if not repo_url:
        return ""
    if repo_url.startswith("https://") and username and token:
        # Strip the https:// and rebuild with authentication tokens
        return f"https://{username}:{token}@{repo_url[8:]}"
    return repo_url

_DATA_DB_KEYS = [
    "category", "title", "imdb_id", "year", "size", "group", "date_added",
    "quality", "resolution", "codec", "audio", "season", "episode",
    "episode_name", "channels", "network", "extra", "filename", "link_source",
    "languages", "v_quality", "official_title", "official_year", "container",
]
_STATS_DB_KEYS = [
    "category", "title", "imdb_id", "year", "size", "group", "date_added",
    "quality", "resolution", "codec", "audio", "v_quality",
    "official_title", "official_year",
]


def _format_export_size(size_val, size_bytes) -> str:
    if size_val:
        return size_val
    if size_bytes:
        b = float(size_bytes)
        for unit in ("Bytes", "KB", "MB", "GB", "TB"):
            if b < 1024.0:
                return f"{b:.2f} {unit}" if unit in ("GB", "TB") else f"{b:.0f} {unit}"
            b /= 1024.0
    return "N/A"


def _extract_media_id(raw_name: str) -> Optional[str]:
    m_imdb = re.search(r"imdbid[-_](tt\d+)", raw_name, re.I)
    if m_imdb:
        return m_imdb.group(1)
    m_tmdb = re.search(r"tmdbid[-_](\d+)", raw_name, re.I)
    if m_tmdb:
        return m_tmdb.group(1)
    return None


def _parse_date_added(item: dict) -> datetime:
    da = item.get("date_added")
    if not da:
        return datetime.min
    try:
        return datetime.strptime(da, "%d/%m/%Y %H:%M:%S")
    except Exception:
        return datetime.min


def _write_gzip_db(path: str, payload: dict) -> bytes:
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    compressed = gzip.compress(raw)
    with open(path, "wb") as f:
        f.write(compressed)
    return compressed


async def _load_db_releases(seen_filenames: set) -> list[dict]:
    db_links = []
    try:
        async with get_db_ctx() as session:
            stmt = select(DownloadLink).options(selectinload(DownloadLink.metadata_rel))
            db_links = (await session.execute(stmt)).scalars().all()
        logger.info(f"Loaded {len(db_links)} link(s) from DDLtower database.")
    except Exception as e:
        logger.warning(f"Warning: Could not read from database: {e}")

    local_tz = datetime.now().astimezone().tzinfo
    parsed_list = []
    for link in db_links:
        if not link.filename:
            continue
        cleaned_filename = clean_filename(link.filename)
        if cleaned_filename in seen_filenames:
            continue
        try:
            parsed = parse_filename(cleaned_filename)
        except ValueError:
            continue

        parsed["filename"] = cleaned_filename
        parsed["imdb_id"] = link.imdb_id
        parsed["link_source"] = link.source_name

        if link.metadata_rel:
            official_title = link.metadata_rel.title_fr or link.metadata_rel.official_title
            if official_title:
                parsed["official_title"] = official_title
            if link.metadata_rel.year:
                parsed["official_year"] = link.metadata_rel.year

        if link.last_checked:
            lc = link.last_checked
            if lc.tzinfo is None:
                lc = lc.replace(tzinfo=timezone.utc)
            parsed["date_added"] = lc.astimezone(local_tz).strftime("%d/%m/%Y %H:%M:%S")
        else:
            parsed["date_added"] = datetime.now().strftime("%d/%m/%Y %H:%M:%S")

        parsed["size"] = _format_export_size(link.size, link.size_bytes)
        parsed_list.append(parsed)
        seen_filenames.add(cleaned_filename)

    return parsed_list


def _load_input_file_releases(input_file: str, seen_filenames: set) -> list[dict]:
    if not os.path.exists(input_file):
        logger.error(f"Error: Input file '{input_file}' does not exist.")
        sys.exit(1)
    logger.info(f"Reading extra releases from file: {input_file}")

    parsed_list = []
    if input_file.endswith(".json"):
        with open(input_file, "r", encoding="utf-8") as f:
            json_data = json.load(f)
        for record in json_data:
            filename = record[0]
            if not filename:
                continue
            cleaned_filename = clean_filename(filename)
            if cleaned_filename in seen_filenames:
                continue
            try:
                parsed = parse_filename(cleaned_filename)
            except ValueError:
                continue

            imdb_id = (record[4] if len(record) > 4 else None) or _extract_media_id(filename)
            parsed["filename"] = cleaned_filename
            parsed["imdb_id"] = imdb_id
            parsed["link_source"] = record[5] if len(record) > 5 else None
            parsed["date_added"] = record[1] or datetime.now().strftime("%d/%m/%Y %H:%M:%S")
            parsed["size"] = _format_export_size(record[2], record[3])
            parsed_list.append(parsed)
            seen_filenames.add(cleaned_filename)
    else:
        with open(input_file, "r", encoding="utf-8") as f:
            releases = [line.strip() for line in f if line.strip()]
        for raw in releases:
            cleaned_r = clean_filename(raw)
            if cleaned_r in seen_filenames:
                continue
            try:
                parsed = parse_filename(cleaned_r)
            except ValueError:
                continue

            m_src = re.search(r"(?i)(wawacity|zone-telechargement)", raw)
            parsed["filename"] = cleaned_r
            parsed["imdb_id"] = _extract_media_id(raw)
            parsed["link_source"] = (
                ("Wawacity" if m_src.group(1).lower() == "wawacity" else "Zone-Telechargement") if m_src else None
            )
            parsed["date_added"] = datetime.now().strftime("%d/%m/%Y %H:%M:%S")
            parsed["size"] = "N/A"
            parsed_list.append(parsed)
            seen_filenames.add(cleaned_r)

    return parsed_list


def _load_and_merge_existing(output_dir: str, parsed_list: list[dict]) -> list[dict]:
    existing_releases = []
    db_path = os.path.join(output_dir, "data.db.gz")
    if os.path.exists(db_path):
        try:
            with open(db_path, "rb") as f:
                loaded_data = json.loads(gzip.decompress(f.read()).decode("utf-8"))
            if isinstance(loaded_data, dict) and "keys" in loaded_data and "rows" in loaded_data:
                keys_loaded = loaded_data["keys"]
                for row in loaded_data["rows"]:
                    existing_releases.append(
                        {keys_loaded[idx]: val for idx, val in enumerate(row) if val is not None}
                    )
            else:
                existing_releases = loaded_data
            logger.info(f"Loaded {len(existing_releases)} existing release(s) from {os.path.basename(db_path)}.")
        except Exception as e:
            logger.error(f"Warning: Failed to load existing database: {e}")

    valid_existing = []
    for item in existing_releases:
        fname = item.get("filename")
        if not fname:
            continue
        try:
            parsed_val = parse_filename(fname)
            for k, v in parsed_val.items():
                if k not in item or item[k] is None:
                    item[k] = v
            valid_existing.append(item)
        except ValueError:
            logger.info(f"[EXPORT] Excluding invalid/obfuscated existing release from merge: {fname}")

    existing_filenames = {item["filename"] for item in valid_existing}
    merged_list = list(valid_existing)
    for item in parsed_list:
        if item["filename"] not in existing_filenames:
            merged_list.append(item)
            existing_filenames.add(item["filename"])

    merged_list.sort(key=_parse_date_added, reverse=True)
    return merged_list


def _prepare_git_repo(clone_dir: str, auth_url: str) -> None:
    os.makedirs(clone_dir, exist_ok=True)
    git_dir = os.path.join(clone_dir, ".git")
    if not os.path.exists(git_dir):
        logger.info("[GIT] Cloning default branch from remote...")
        if os.path.exists(clone_dir) and os.listdir(clone_dir):
            logger.info(f"[GIT] Cleaning clone directory {clone_dir}...")
            shutil.rmtree(clone_dir)
            os.makedirs(clone_dir, exist_ok=True)
        run_git_cmd(["git", "clone", auth_url, "."], cwd=clone_dir)
    else:
        for root, _, files in os.walk(git_dir):
            for file in files:
                if file.endswith(".lock"):
                    lock_path = os.path.join(root, file)
                    try:
                        os.remove(lock_path)
                        logger.info(f"[GIT] Removed stale lock file: {lock_path}")
                    except Exception as e:
                        logger.warning(f"[GIT] Warning: could not remove {lock_path}: {e}")
        logger.info("[GIT] Updating remote URL and fetching...")
        run_git_cmd(["git", "remote", "set-url", "origin", auth_url], cwd=clone_dir)
        run_git_cmd(["git", "fetch", "--prune", "origin"], cwd=clone_dir)

    if settings.GIT_USERNAME:
        run_git_cmd(["git", "config", "user.name", settings.GIT_USERNAME], cwd=clone_dir)
    if settings.GIT_EMAIL:
        run_git_cmd(["git", "config", "user.email", settings.GIT_EMAIL], cwd=clone_dir)


def _update_changelog_on_main(clone_dir: str, timestamp: str, total_entries: int) -> None:
    logger.info("[GIT] Updating CHANGELOG.md on main branch to trigger workflow...")
    try:
        run_git_cmd(["git", "fetch", "origin", "main"], cwd=clone_dir)
        run_git_cmd(["git", "checkout", "-f", "main"], cwd=clone_dir)
        run_git_cmd(["git", "pull", "origin", "main"], cwd=clone_dir)

        changelog_path = os.path.join(clone_dir, "CHANGELOG.md")
        new_entry = (
            f"## Mise à jour automatique\n"
            f"- **Date :** {timestamp}\n"
            f"- **Entrées totales :** {total_entries}\n\n"
        )
        if os.path.exists(changelog_path):
            with open(changelog_path, "r", encoding="utf-8") as f:
                existing_content = f.read()
        else:
            existing_content = "# Historique des mises à jour\n\n"

        with open(changelog_path, "w", encoding="utf-8") as f:
            f.write(new_entry + existing_content)

        run_git_cmd(["git", "add", "CHANGELOG.md"], cwd=clone_dir)
        run_git_cmd(["git", "commit", "-m", f"docs: update changelog {timestamp}"], cwd=clone_dir)
        run_git_cmd(["git", "push", "origin", "main"], cwd=clone_dir)
        logger.info("[GIT] CHANGELOG.md updated and pushed to main branch successfully!")
    except Exception as e:
        logger.error(f"[GIT] Warning: Failed to update CHANGELOG.md on main branch: {e}")


def _sync_git_remote(generated_files: list[tuple[str, bytes]], total_entries: int) -> None:
    logger.info("--- [GIT] Git Remote Sync Operations ---")
    if not settings.GIT_REPO_URL:
        logger.error("ERROR: git.repo_url is not configured.")
        return

    clone_dir = settings.GIT_CLONE_DIR
    auth_url = get_authenticated_url(settings.GIT_REPO_URL, settings.GIT_USERNAME, settings.GIT_TOKEN)
    _prepare_git_repo(clone_dir, auth_url)

    try:
        run_git_cmd(["git", "rev-parse", "--verify", f"origin/{settings.GIT_BRANCH}"], cwd=clone_dir)
    except Exception:
        pass

    logger.info(f"[GIT] Creating orphan commit on branch '{settings.GIT_BRANCH}'...")
    try:
        run_git_cmd(["git", "checkout", "--detach"], cwd=clone_dir)
    except Exception:
        pass
    try:
        run_git_cmd(["git", "branch", "-D", settings.GIT_BRANCH], cwd=clone_dir)
        logger.info(f"[GIT] Deleted existing local branch '{settings.GIT_BRANCH}'.")
    except Exception:
        pass
    run_git_cmd(["git", "checkout", "--orphan", settings.GIT_BRANCH], cwd=clone_dir)
    run_git_cmd(["git", "rm", "-rf", "--cached", "."], cwd=clone_dir)

    git_target_dir = clone_dir
    if os.path.isdir(os.path.join(clone_dir, "web", "data")):
        git_target_dir = os.path.join(clone_dir, "web", "data")
    elif os.path.isdir(os.path.join(clone_dir, "data")):
        git_target_dir = os.path.join(clone_dir, "data")

    logger.info(f"[GIT] Copying files to: {git_target_dir}")
    os.makedirs(git_target_dir, exist_ok=True)

    files_added = []
    for fname, fbytes in generated_files:
        if settings.GIT_EXPORT_TYPE == "stats" and fname != "stats.db.gz":
            logger.info(f"[GIT] Skipping {fname} from Git sync (GIT_EXPORT_TYPE is stats)")
            continue
        if settings.GIT_EXPORT_TYPE == "data" and fname != "data.db.gz":
            logger.info(f"[GIT] Skipping {fname} from Git sync (GIT_EXPORT_TYPE is data)")
            continue

        git_file_path = os.path.join(git_target_dir, fname)
        with open(git_file_path, "wb") as f:
            f.write(fbytes)
        run_git_cmd(["git", "add", os.path.relpath(git_file_path, clone_dir)], cwd=clone_dir)
        files_added.append(fname)

    if not files_added:
        logger.info("[GIT] No files to export, skipping commit.")
        return

    logger.info("[GIT] Committing orphan snapshot...")
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    run_git_cmd(["git", "commit", "-m", f"update data: {timestamp}"], cwd=clone_dir)
    logger.info("[GIT] Force-pushing orphan commit to remote (single-commit branch)...")
    run_git_cmd(["git", "push", "origin", settings.GIT_BRANCH, "--force"], cwd=clone_dir)
    logger.info("[GIT] Push completed successfully!")
    _update_changelog_on_main(clone_dir, timestamp, total_entries)


class ExportService:
    @staticmethod
    async def run_export(export_type: str = "all", output_dir: Optional[str] = None, input_file: Optional[str] = None):
        logger.info(f"--- Starting Export (Type: {export_type}) ---")
        output_dir = output_dir or settings.DATA_EXPORT_DIR
        logger.info(f"Local output directory: {output_dir}")
        os.makedirs(output_dir, exist_ok=True)

        seen_filenames = set()
        parsed_list = await _load_db_releases(seen_filenames)
        if input_file:
            parsed_list.extend(_load_input_file_releases(input_file, seen_filenames))

        merged_list = _load_and_merge_existing(output_dir, parsed_list)

        generated_files = []
        if export_type in ("all", "data"):
            data_db_path = os.path.join(output_dir, "data.db.gz")
            rows = [[item.get(k) for k in _DATA_DB_KEYS] for item in merged_list]
            compressed_bytes = await asyncio.to_thread(_write_gzip_db, data_db_path, {"keys": _DATA_DB_KEYS, "rows": rows})
            logger.info(f"SUCCESS: Saved explorer database to: {data_db_path}")
            generated_files.append(("data.db.gz", compressed_bytes))

        if export_type in ("all", "stats"):
            stats_db_path = os.path.join(output_dir, "stats.db.gz")
            stats_rows = [[item.get(k) for k in _STATS_DB_KEYS] for item in merged_list]
            compressed_stats_bytes = await asyncio.to_thread(
                _write_gzip_db, stats_db_path, {"keys": _STATS_DB_KEYS, "rows": stats_rows}
            )
            logger.info(f"SUCCESS: Saved stats database to: {stats_db_path}")
            generated_files.append(("stats.db.gz", compressed_stats_bytes))

        if settings.GIT_ENABLED:
            await asyncio.to_thread(_sync_git_remote, generated_files, len(merged_list))
