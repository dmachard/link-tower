import os
import shutil
import subprocess
import re
from pathlib import Path
from typing import List, Optional
from app.core.config import settings
import logging

logger = logging.getLogger(__name__)

class ExtractionService:
    def __init__(self, download_dir: str = settings.DOWNLOAD_DIR):
        self.download_dir = Path(download_dir)

    def is_rar(self, file_path: str) -> bool:
        """Checks if a file is a RAR archive."""
        return file_path.lower().endswith('.rar')

    def is_zip(self, file_path: str) -> bool:
        """Checks if a file is a ZIP archive."""
        return file_path.lower().endswith('.zip')

    def is_archive(self, file_path: str) -> bool:
        """Checks if a file is an archive supported for extraction (RAR or ZIP)."""
        return self.is_rar(file_path) or self.is_zip(file_path)

    def get_rar_parts(self, file_path: str) -> List[str]:
        """
        If it's a multi-part RAR, returns the list of all parts.
        Otherwise returns only the file itself.
        """
        path = Path(file_path)
        name = path.name
        
        # Detection of multi-part patterns: .part01.rar, .part1.rar, .r01, etc.
        part_match = re.search(r'\.part(\d+)\.rar$', name, re.I)
        if part_match:
            base = name[:part_match.start()]
            pattern = re.compile(re.escape(base) + r'\.part\d+\.rar$', re.I)
            return [str(f) for f in path.parent.glob('*') if pattern.match(f.name)]
        
        return [str(path)]

    def check_missing_parts(self, file_path: str) -> List[int]:
        """
        For a multi-part RAR, returns a list of missing part numbers.
        If no parts are missing (or it's not a multi-part RAR), returns an empty list.
        """
        path = Path(file_path)
        name = path.name
        part_match = re.search(r'\.part(\d+)\.rar$', name, re.I)
        if not part_match:
            return []

        base = name[:part_match.start()]
        pattern = re.compile(re.escape(base) + r'\.part(\d+)\.rar$', re.I)
        
        # Scan directory for existing parts and extract their numbers
        existing_part_numbers = set()
        for f in path.parent.glob('*'):
            m = pattern.match(f.name)
            if m:
                existing_part_numbers.add(int(m.group(1)))
                
        if not existing_part_numbers:
            return []
            
        max_part = max(existing_part_numbers)
        # Determine if parts start at 0 or 1
        start_part = 0 if 0 in existing_part_numbers else 1
        
        expected_parts = set(range(start_part, max_part + 1))
        missing = sorted(list(expected_parts - existing_part_numbers))
        return missing

    def should_extract(self, file_path: str, active_downloads: dict = None) -> bool:
        """
        Determines if this file should trigger an extraction.
        For ZIP archives, returns True immediately.
        For multi-part RAR, only triggers if all parts are present on disk
        and no other parts are currently downloading for the same group.
        """
        path = Path(file_path)
        name = path.name
        
        if self.is_zip(file_path):
            return True

        if not self.is_rar(file_path):
            return False
            
        part_match = re.search(r'\.part(\d+)\.rar$', name, re.I)
        if part_match:
            # 1. Check if any parts are missing on disk
            missing_parts = self.check_missing_parts(file_path)
            if missing_parts:
                logger.info(f"[EXTRACTION] Skipping {name} because some parts are missing: {missing_parts}")
                return False

            # 2. Check if all files in this group are finished in active_downloads
            if active_downloads:
                base = name[:part_match.start()]
                
                # Find the group in active_downloads
                for group_name, group_info in active_downloads.items():
                    if group_name.lower() in base.lower() or base.lower() in group_name.lower():
                        # Check if all files in this group are finished
                        for fn, info in group_info.get("files", {}).items():
                            if info.get("status") != "done" and info.get("progress", 0) < 100:
                                logger.info(f"[EXTRACTION] Skipping {name} for now because {fn} is not done (status: {info.get('status')}, {info.get('progress', 0)}%).")
                                return False
        
        return True

    def get_first_part(self, file_path: str) -> str:
        """Finds the first volume of a multi-part archive."""
        parts = self.get_rar_parts(file_path)
        if not parts:
            return file_path
        # Sort parts lexicographically. .part1.rar or .rar usually comes first.
        parts.sort()
        return parts[0]

    def _cleanup_and_promote(self, dest_dir: Path, archive_parts: List[str], parent_dir: Path, category: str = None, title: str = None, year: int = None, season: str = None, episode: str = None) -> List[str]:
        """Shared cleanup of archive parts, non-video files, and promotion of video files."""
        from app.services.library_service import library_service

        # 1. Cleanup: Delete archive parts
        if settings.DELETE_RAR_AFTER_EXTRACTION:
            for part in archive_parts:
                try:
                    if os.path.exists(part):
                        os.remove(part)
                        logger.info(f"[EXTRACTION] Deleted archive part: {Path(part).name}")
                except Exception as e:
                    logger.info(f"[EXTRACTION] Could not delete {part}: {e}")
        
        # 2. Cleanup: Delete everything that is NOT a video file
        video_files = []
        logger.info(f"[EXTRACTION] Cleaning up non-video files in {dest_dir}...")
        for root, dirs, files in os.walk(dest_dir, topdown=False):
            for file in files:
                file_p = Path(root) / file
                if file_p.suffix.lower() in settings.VIDEO_EXTENSIONS:
                    video_files.append(file_p)
                else:
                    try:
                        file_p.unlink()
                        logger.info(f"[EXTRACTION] Deleted non-video: {file}")
                    except Exception as e:
                        logger.info(f"[EXTRACTION] Could not delete {file_p}: {e}")
            
            # Remove empty subdirectories
            for d in dirs:
                dir_path = Path(root) / d
                try:
                    if dir_path.exists() and not any(dir_path.iterdir()):
                        dir_path.rmdir()
                except OSError:
                    pass
        
        # 3. Promote video file to root and remove empty folder
        promoted_files = []
        if video_files:
            for video_p in video_files:
                new_path = parent_dir / video_p.name
                try:
                    if not new_path.exists():
                        shutil.move(str(video_p), str(new_path))
                        logger.info(f"[EXTRACTION] Promoted {video_p.name} to {parent_dir}")
                        promoted_files.append(video_p.name)
                        
                        # Library Organization (Movies & Series)
                        if category in ["movie", "series"]:
                            library_service.organize_file(str(new_path), category, title=title, year=year, season=season, episode=episode)
                    else:
                        logger.info(f"[EXTRACTION] {video_p.name} already exists in destination, skipping move.")
                        promoted_files.append(video_p.name)
                except Exception as e:
                    logger.info(f"[EXTRACTION] Could not move {video_p.name}: {e}")
            
            # Finally remove the folder if empty or if we decided so
            try:
                if dest_dir.exists():
                    shutil.rmtree(dest_dir)
                    logger.info(f"[EXTRACTION] Removed temporary folder {dest_dir}")
            except Exception as e:
                logger.info(f"[EXTRACTION] Could not remove folder {dest_dir}: {e}")

        return promoted_files

    async def extract_zip(self, file_path: str, active_downloads: dict = None, category: str = None, title: str = None, year: int = None, season: str = None, episode: str = None) -> tuple:
        """
        Extracts a ZIP archive using Python's zipfile module.
        Returns a tuple: (success: bool, promoted_files: List[str])
        """
        import asyncio
        import zipfile

        path = Path(file_path)
        folder_name = re.sub(r'\.zip$', '', path.name, flags=re.I)
        dest_dir = path.parent / folder_name
        dest_dir.mkdir(parents=True, exist_ok=True)

        logger.info(f"[EXTRACTION] Starting ZIP extraction from {path.name} to {dest_dir}...")

        def _unzip():
            with zipfile.ZipFile(path, 'r') as zip_ref:
                zip_ref.extractall(dest_dir)

        try:
            await asyncio.to_thread(_unzip)
            logger.info(f"[EXTRACTION] Successfully extracted ZIP {path.name}")
            promoted_files = await asyncio.to_thread(
                self._cleanup_and_promote,
                dest_dir=dest_dir,
                archive_parts=[str(path)],
                parent_dir=path.parent,
                category=category,
                title=title,
                year=year,
                season=season,
                episode=episode
            )
            return True, promoted_files
        except Exception as e:
            logger.info(f"[EXTRACTION] Exception during ZIP extraction of {path.name}: {str(e)}")
            return False, []

    async def extract_rar(self, file_path: str, active_downloads: dict = None, category: str = None, title: str = None, year: int = None, season: str = None, episode: str = None) -> tuple:
        """
        Extracts a RAR archive using the system unrar command.
        Ensures extraction starts from the first volume.
        Returns a tuple: (success: bool, promoted_files: List[str])
        """
        if not self.should_extract(file_path, active_downloads):
            return False, []

        path = Path(file_path)
        # Identify the first volume to start extraction
        first_part_path = Path(self.get_first_part(file_path))
        
        # Create a destination folder with the same name as the archive (without extension)
        folder_name = re.sub(r'\.part\d+\.rar$', '', path.name, flags=re.I)
        folder_name = re.sub(r'\.rar$', '', folder_name, flags=re.I)
        
        dest_dir = path.parent / folder_name
        dest_dir.mkdir(parents=True, exist_ok=True)

        logger.info(f"[EXTRACTION] Starting extraction from {first_part_path.name} to {dest_dir}...")
        
        try:
            import asyncio
            proc = await asyncio.create_subprocess_exec(
                "unrar", "x", "-o+", "-y", str(first_part_path), str(dest_dir),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, stderr = await proc.communicate()
            
            if proc.returncode == 0:
                logger.info(f"[EXTRACTION] Successfully extracted {path.name}")
                parts = self.get_rar_parts(file_path)
                promoted_files = await asyncio.to_thread(
                    self._cleanup_and_promote,
                    dest_dir=dest_dir,
                    archive_parts=parts,
                    parent_dir=path.parent,
                    category=category,
                    title=title,
                    year=year,
                    season=season,
                    episode=episode
                )
                return True, promoted_files
            else:
                stderr_dec = stderr.decode('utf-8', errors='replace')
                logger.error(f"[EXTRACTION] Failed to extract {path.name}: {stderr_dec}")
                return False, []
                
        except Exception as e:
            logger.info(f"[EXTRACTION] Exception during extraction of {path.name}: {str(e)}")
            return False, []

    async def extract_archive(self, file_path: str, active_downloads: dict = None, category: str = None, title: str = None, year: int = None, season: str = None, episode: str = None) -> tuple:
        """Dispatches extraction to extract_zip or extract_rar based on file extension."""
        if self.is_zip(file_path):
            return await self.extract_zip(file_path, active_downloads, category, title, year, season, episode)
        return await self.extract_rar(file_path, active_downloads, category, title, year, season, episode)


extraction_service = ExtractionService()
