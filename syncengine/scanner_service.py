"""Local scan orchestration shared by synchronization strategies."""

import logging
import time

from .pair import SyncPair
from .protocols import ProgressBarFactoryProtocol
from .scanner import DirectoryScanner, ScanResult, SourceFile

logger = logging.getLogger(__name__)


class SyncScannerService:
    """Scan local source trees with optional progress presentation."""

    def __init__(self, progress_bar_factory: ProgressBarFactoryProtocol) -> None:
        self.progress_bar_factory = progress_bar_factory

    def scan_local_files(
        self,
        pair: SyncPair,
        scanner: DirectoryScanner,
        *,
        use_progress: bool = True,
    ) -> ScanResult[SourceFile]:
        if use_progress:
            with self.progress_bar_factory.create_progress_bar() as progress:
                scan_start = time.time()
                task = progress.add_task("Scanning local directory...", total=None)
                scan_result = scanner.scan_source_with_health(pair.source)
                scan_elapsed = time.time() - scan_start
                progress.update(
                    task,
                    description=f"Found {len(scan_result.files)} local file(s)",
                )
        else:
            scan_start = time.time()
            scan_result = scanner.scan_source_with_health(pair.source)
            scan_elapsed = time.time() - scan_start

        logger.debug(
            "Local scan took %.2fs for %d files",
            scan_elapsed,
            len(scan_result.files),
        )
        return scan_result
