import os
import shutil
import re
from pathlib import Path
from app.core.config import settings
import logging

logger = logging.getLogger(__name__)

class LibraryService:
    def __init__(self):
        self.movies_dir = Path(settings.LIBRARY_MOVIES_DIR)
        self.series_dir = Path(settings.LIBRARY_SERIES_DIR)
        self.youtube_dir = Path(settings.LIBRARY_YOUTUBE_DIR)
        try:
            self.movies_dir.mkdir(parents=True, exist_ok=True)
            self.series_dir.mkdir(parents=True, exist_ok=True)
            self.youtube_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            # Fallback to /tmp in CI or restricted environments where /app is not writable
            self.movies_dir = Path("/tmp/ddltower/movies")
            self.series_dir = Path("/tmp/ddltower/series")
            self.youtube_dir = Path("/tmp/ddltower/youtube")
            self.movies_dir.mkdir(parents=True, exist_ok=True)
            self.series_dir.mkdir(parents=True, exist_ok=True)
            self.youtube_dir.mkdir(parents=True, exist_ok=True)

    def _sanitize_path(self, name: str) -> str:
        """Removes or replaces characters that are invalid for file paths."""
        if not name: return "Unknown"
        # Replace : / \ with space or dash
        s = re.sub(r'[:/\\]', ' ', name)
        # Remove other potentially problematic characters
        s = re.sub(r'[<>|?*"]', '', s)
        return s.strip()

    def _delete_file(self, item: Path):
        """Helper to delete a file from library and its corresponding file/symlink in download folder."""
        # 1. Delete from download dir
        try:
            download_path = Path(settings.DOWNLOAD_DIR) / item.name
            if download_path.exists() or download_path.is_symlink():
                logger.info(f"[LIBRARY] Deleting corresponding download item: {download_path.name}")
                download_path.unlink()
        except Exception as e:
            logger.error(f"[LIBRARY] Error deleting download item {item.name}: {e}")
            
        # 2. Delete from library
        try:
            logger.info(f"[LIBRARY] Deleting library item: {item.name}")
            item.unlink()
        except Exception as e:
            logger.error(f"[LIBRARY] Error deleting library item {item.name}: {e}")

    def organize_file(self, file_path: str, category: str = "movie", title: str = None, year: int = None, season: str = None, episode: str = None, old_filenames: list = None) -> bool:
        """
        Organizes a file based on its category and removes older versions if they exist.
        - Movies: Moves to movies_dir, deletes other files with same title/year.
        - Series: Moves to series_dir/(Title (Year))/, deletes other files with same SxxExx.
        """
        if category not in ["movie", "series", "youtube"]:
            return False

        try:
            src = Path(file_path)
            if not src.exists():
                logger.error(f"[LIBRARY] Error: Source file {file_path} does not exist.")
                return False

            # Fallback parsing du nom de fichier si les métadonnées manquent
            if category in ["movie", "series"] and (not title or not year or (category == "series" and (not season or not episode))):
                from app.services.parser_service import parser_service
                parsed = parser_service.parse_filename(src.name)
                if not title:
                    title = parsed.get("title")
                if not year:
                    year = parsed.get("year")
                if category == "series":
                    if not season:
                        season = parsed.get("season")
                    if not episode:
                        episode = parsed.get("episode")

            # Determine destination folder and Cleanup old versions
            if category == "youtube":
                target_base_dir = self.youtube_dir
            elif category == "movie":
                target_base_dir = self.movies_dir
                if title:
                    for item in target_base_dir.iterdir():
                        if item.is_file() and item.name != src.name:
                            # 1. Match from explicit old_filenames
                            if old_filenames and item.name in old_filenames:
                                self._delete_file(item)
                                continue

                            # 2. Basic match: title in filename + year in filename
                            import unicodedata
                            def normalize_str(s):
                                s = unicodedata.normalize('NFKD', s).encode('ASCII', 'ignore').decode('utf-8').lower()
                                s = re.sub(r'[^a-z0-9]', '.', s)
                                return re.sub(r'\.+', '.', s).strip('.')
                            
                            from app.services.parser_service import parser_service
                            parsed_title_res = parser_service.parse_filename(title)
                            parsed_clean_title = parsed_title_res.get("title", title)
                            
                            norm_clean_title = normalize_str(parsed_clean_title)
                            norm_item_name = normalize_str(item.name)
                            
                            match_str = f".{norm_clean_title}."
                            item_str = f".{norm_item_name}."
                            
                            if match_str in item_str:
                                if not year or str(year) in item.name:
                                    self._delete_file(item)
            else: # series
                s_title = self._sanitize_path(title or "Unknown-Series")
                # Capitalize each word for cleaner default names (e.g., "FROM" -> "From")
                s_title = s_title.title()
                folder_name = f"{s_title} ({year})" if year else s_title
                
                target_base_dir = self.series_dir / folder_name
                
                # Check for existing folder with different case to avoid duplicates
                if self.series_dir.exists():
                    for existing in self.series_dir.iterdir():
                        if existing.is_dir() and existing.name.lower() == folder_name.lower():
                            target_base_dir = existing
                            break
                            
                target_base_dir.mkdir(parents=True, exist_ok=True)
                
                # Cleanup old episode versions
                if season and episode:
                    s_num = str(season).zfill(2)
                    e_num = str(episode).zfill(2)
                    patterns = [f"S{s_num}E{e_num}", f"S{s_num} E{e_num}"]
                    for item in target_base_dir.iterdir():
                        if item.is_file() and item.name != src.name:
                            if any(p in item.name.upper() for p in patterns):
                                self._delete_file(item)
            
            dest = target_base_dir / src.name
            
            # If the destination already exists (exact same filename), we don't overwrite
            if dest.exists():
                logger.info(f"[LIBRARY] Skipping: {src.name} already exists in library ({dest})")
                return False

            # Move the real file to the library
            shutil.move(str(src), str(dest))
            
            logger.info(f"[LIBRARY] Successfully organized {category} {src.name} to {dest}")
            return True

        except Exception as e:
            logger.error(f"[LIBRARY] Error organizing {category} {file_path}: {e}")
            return False

    def find_in_library(self, filename: str) -> Optional[Path]:
        """
        Checks if a file with the same name exists anywhere in the library.
        Returns the Path if found, None otherwise.
        """
        # Check movies (direct child of movies_dir)
        movie_path = self.movies_dir / filename
        if movie_path.exists():
            return movie_path
        
        # Check series (one level deep: series_dir / Series Folder / filename)
        if self.series_dir.exists():
            for folder in self.series_dir.iterdir():
                if folder.is_dir():
                    p = folder / filename
                    if p.exists():
                        return p
        
        return None

    def find_by_metadata(self, title: str, year: int = None, category: str = "movie") -> Optional[Path]:
        """
        Checks if a file matching the given title and year exists in the library.
        Useful when the filename in history (.rar) doesn't match the extracted file (.mkv).
        """
        if not title:
            return None
            
        from app.services.parser_service import parser_service
        parsed_clean_title = parser_service.parse_filename(title).get("title", title)
        
        import unicodedata
        def normalize_str(s):
            s = unicodedata.normalize('NFKD', s).encode('ASCII', 'ignore').decode('utf-8').lower()
            s = re.sub(r'[^a-z0-9]', '.', s)
            return re.sub(r'\.+', '.', s).strip('.')
            
        norm_clean_title = normalize_str(parsed_clean_title)
        match_str = f".{norm_clean_title}."
        
        if category == "movie":
            if not self.movies_dir.exists(): return None
            for item in self.movies_dir.iterdir():
                if item.is_file():
                    item_str = f".{normalize_str(item.name)}."
                    if match_str in item_str:
                        if not year or str(year) in item.name:
                            return item
        elif category == "series":
            # For series we would need season/episode, but usually this is used for movies
            pass
            
        return None

library_service = LibraryService()
