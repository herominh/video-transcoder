"""Run one claimed execution to its result (contract README 15.1, from rule 3 on).

JobRunner.run() is the job runner core.protocol.handler.handle() hands a claimed execution to. It
returns the execution's one ending, sealed: `transcode.result.completed` once the generation and its
manifest are stored under the granted prefix, `transcode.result.failed` for every other ending, with
the typed failure and the stage it ended in. Before returning either result to the handler for its
callback and job output, it attempts to store that same sealed result's carrier at `result.json`
(rule 9). This best-effort PUT uses the generation writer's deadline and request ceiling, needs no
scratch directory, and never changes the terminal result, even if the deadline passes during it.

The stages, in order (the `stage` of a progress message and of a failed result; null before the first):

    (none)        what is left of the start's wall time becomes the execution's deadline (the handler
                  counts that time from the moment the start began, so the claim has already spent
                  some of it; with none left the execution ends here, before anything else); both
                  storage access profiles, the media profile, the grant's key, the ffmpeg version and
                  both storage clients are settled before anything is read: what cannot work is found
                  before a byte is downloaded or encoded
    probing       the preflight: the source's facts from a bounded conditional read and its admission;
                  then the plan: the renditions and the room they may take, so that a source that
                  cannot be planned or does not fit fails before it is downloaded
    downloading   the whole source into the scratch directory
    transcoding   the planned renditions, in parallel (three at most) where each can be given its own room
                  up front, one at a time otherwise, within their output allowance
    finalizing    the thumbnail, the master playlist, the manifest, the manifest's self-check, and
                  the self-check of the completed result, built once for it and dropped: a result the
                  worker's own validator would refuse is found before anything is uploaded
    uploading     the files the manifest lists, then the manifest; the result is built anew after it

A dispatch of protocol 2.2.0 (the capability exchange, README 15.4) runs the same stages without any storage
credential: no access profile is resolved and no storage client is made. Right after the wall-time check the
execution makes its capability client (core/protocol/capabilities_client.py), its heartbeat (core/job/heartbeat.py)
and its HTTP session (core/net/transport.py). Entering a stage reports it with one request (for `probing` asking the
source's read URL as well), and the preflight's admitted duration is reported from `downloading` on. The source is
read through that URL (core/source_reader.py UrlRangeSource) on that session, the generation and the stored result
are written through put URLs (core/job/url_upload.py), each lane of the upload on a session of its own
(upload_session()). The execution looks at its authority as it enters a stage and between
the objects it uploads, and every bounded process it runs is stopped once the authority is lost
(core/bounded_process.py stopped_when()); an execution whose authority was lost ends with that failure
(authority_refused, not retryable, at the stage it was in), whatever its stage then failed with. The heartbeat is
stopped and the session closed before run() returns, however it ends. Once the terminal result is sealed the
client's work is ended (no further retried request or heartbeat), and the stored result is one exchange and one PUT,
never tried again (contract 15.1 rule 9: storing it never holds back the report). A dispatch of any other version runs
as it always did.

Everything the execution writes locally lives in one scratch directory of its own, removed whatever
the ending. The media key of the grant goes to the encode and nowhere else, and the storage credentials
to the two client factories (one for the source, one for the output) and nowhere else: neither is
logged, put in a message or written by this module (README 15.1, rules 4 and 5). The key is dropped
from the grant as soon as the transcoding stage ends, however it ends, and in any case before run()
returns: the finalizing and uploading stages run without it (rule 4). A bug is logged by its
class and its stack only: an unexpected error's own text can quote anything, so it reaches no log line.
Nor does a failing log put it on standard error: a line that tells of an error this module caught is
written once the `except` block that caught it has ended. A log handler that fails on a line does not
raise: Python's logging prints a report of its own, with every error that failure is chained to, which
inside the block would be the caught error with its own text (a path, an endpoint, a bug's message).

The execution holds an exclusive lock on its scratch directory from right after it made it until after
it removed it (core/job/scratch.py), so that another process on the same scratch root, removing at its
start what a killed process left behind, passes over it. An OSError while the directory is made or
locked ends the execution typed, never as a bug and never for good: a full disk is the retryable
resource_exhausted / scratch_full, any other the retryable resource_exhausted / scratch_create_failed,
a directory that is missing or may not be written included (the process start refuses a scratch root
it cannot use, core/job/config.py, so what fails here is this one worker's trouble after its start).
The storage clients the execution made are closed before run() returns, best effort, unless the process
has abandoned a storage request, which may still be using one (core/job/storage.py abandoned_requests()).

A result says how much of the source was read: the larger of what the preflight read and what the
download wrote, never their sum, because the download reads again what the preflight read. A failed
result says so only once the preflight read the source, and not when the failure is that the object
was no longer the recorded one (source_integrity_mismatch / source_changed): it claims no observation
of an object that is not the one the Hub recorded.

A stage that runs out of time ends the execution for good (`deadline_exceeded` is not retryable there: a
limit that is too small must not become a paid retry loop). One exception lives in the preflight: when
its own time budget ran out while the storage was the slow party, it fails retryable instead
(core/probe.py, source_unavailable / probe_source_slow). So that the Hub and an operator can tell a
limit that is too small from a start whose claim took most of the time, the detail of a failed
`deadline_exceeded` result ends with how much of the start's wall time was gone before the execution began, in
whole seconds: the failure's own detail first, never cut, so one that leaves no room goes without, and
so does an execution whose reading of the time left lay too far back to be counted.
"""

from __future__ import annotations

import contextvars
import errno
import logging
import shutil
import sys
import tempfile
import threading
import time
import traceback
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable

from core.admission import RequestLimits
from core.bounded_process import MS_PER_SECOND, Deadline, stopped_when
from core.encode import ArtifactFile, OutputAllowance, RenditionOutput, encode_rendition
from core.encode_command import EncodeSource
from core.failure import DETAIL_MAX_CHARS, Diagnostic, Failure, WorkerFailure, make_detail
from core.hls_key import KEY_BYTES
from core.net.clock import stop_line_within
from core.net.transport import AbandonableHttpSession, ClosableHttpSession, RequestsSession
from core.package import (
    CONTRACT_MAX_DIAGNOSTICS,
    CONTRACT_MAX_DURATION_MS,
    ENCRYPTION_AES_128,
    MANIFEST_VERSION,
    EncryptionRef,
    ManifestIdentity,
    ManifestOutput,
    ProfileRef,
    manifest_max_bytes,
    reserve_package,
    write_manifest,
    write_master_playlist,
)
from core.probe import run_preflight
from core.profile import MediaProfile, supported_profile
from core.protocol import messages, pipeline
from core.protocol.capabilities_client import CapabilityAnswer, CapabilityClient, GrantedUrl
from core.protocol.context import TrustedContext
from core.protocol.handler import ClaimedExecution, Runtime
from core.protocol.messages import Encoder, ManifestLocator, Media, SourceRead
from core.protocol.outbox import SealedMessage, SelfCheckFailed, seal_message
from core.protocol.registry import Channel, MessageKind, Role
from core.protocol.settings import CAPABILITY_PROTOCOL_VERSION, StorageProfile, UnknownCredentialRef
from core.renditions import RenditionPlan, plan_renditions
from core.source_facts import SourceFacts
from core.source_reader import RangeSource, S3RangeSource, UrlRangeSource
from core.thumbnail import ThumbnailResult, make_thumbnail

from .config import JobSettings
from .ffmpeg_version import installed_ffmpeg_version
from .heartbeat import Heartbeat
from .progress import ProgressReporter
from .reservation import encode_mode, rendition_reservation, scratch_free_bytes
from .scratch import hold_scratch_lock, release_scratch_lock, scratch_prefix
from .storage import (
    DISK_FULL_ERRNOS,
    DOWNLOAD_LANES,
    SCRATCH_FULL,
    DeadlineSource,
    abandoned_requests,
    download_source,
    storage_client,
    upload_client,
    upload_generation,
    upload_result,
)
from .url_upload import upload_generation_by_urls, upload_result_by_url

logger = logging.getLogger(__name__)

# The contract's stage names, in the order this runner goes through them.
STAGE_PROBING = "probing"
STAGE_DOWNLOADING = "downloading"
STAGE_TRANSCODING = "transcoding"
STAGE_FINALIZING = "finalizing"
STAGE_UPLOADING = "uploading"

SOURCE_DIR_NAME = "source"
# A fixed name without an extension: nothing of the source's own name or type reaches the scratch disk.
SOURCE_FILE_NAME = "source"
OUTPUT_DIR_NAME = "output"
WORK_DIR_NAME = "work"
# The two sides of an execution's storage, as a log line and a failure's detail name them.
SIDE_SOURCE = "source"
SIDE_OUTPUT = "output"
# What a failure's detail calls the errno of an OSError that carries none the platform names.
UNKNOWN_ERRNO_NAME = "unknown"
# How many errors of a chain (an error, its cause or the error it interrupted, and so on) a bug's log follows.
MAX_CHAINED_ERRORS = 8
# The class of the failures whose detail says what the start had spent before the execution began, and
# what that detail is made of: the failure's own, then the two numbers in whole seconds.
DEADLINE_EXCEEDED_CLASS = "deadline_exceeded"
# The least number of seconds that can still be counted in milliseconds as a float: what is left of a
# start's wall time is never taken as less (an absurd reading far in the past).
LEAST_COUNTABLE_S = -sys.float_info.max / MS_PER_SECOND
SPENT_BEFORE_START_DETAIL = "{detail}; the start had spent {spent_s} s of its {limit_s} s before the execution began"
# The connections the shared session of a 2.2.0 execution keeps per host: its source reads alone (UrlRangeSource); each
# lane of the upload has a session of its own (upload_session()). The preflight's reads go one at a time (under its
# loopback server's fetch lock), the download's DOWNLOAD_LANES at once (storage.download_source()), and a read given up
# at its ceiling may still hold its connection while its lane's repeat opens one: twice the lanes leave each lane a
# kept connection, and room for that.
URL_SESSION_CONNECTIONS = 2 * DOWNLOAD_LANES
# The connections the session of one lane of a 2.2.0 upload keeps: a lane makes one request at a time, so cutting its
# session when its PUT is given up cuts exactly that request (core/job/url_upload.py).
UPLOAD_SESSION_CONNECTIONS = 1
# The class and the code of the failure that the source was no longer the recorded object (core/source_reader.py).
SOURCE_CHANGED = ("source_integrity_mismatch", "source_changed")
# The name every thread of a parallel encode starts with (one thread per rendition at a time).
RENDITION_THREAD_PREFIX = "vh-rendition"
# The most renditions encoded at once: each ffmpeg takes memory of its own, and a process the kernel kills for
# want of it is a retryable encoder_crashed that every retry meets again. The run measured on 32 vCPU encoded 3.
MAX_PARALLEL_RENDITIONS = 3

UNSUPPORTED_PROFILE = Failure(
    "configuration_error", "unsupported_profile", False,
    "the dispatch names a media profile revision this worker does not hold",
)
GRANT_KEY_MISMATCH = Failure(
    "internal_error", "grant_key_mismatch", False,
    "the grant's media key does not fit the dispatch's encryption",
)
# Retryable, unlike a deadline that passes during a stage: only the claim phase can spend a start's wall
# time before the execution begins, which is a passing fault (a Hub that was slow to grant), and the
# execution did nothing (no read, no encode, no write). A new dispatch has a fresh budget, and the
# attempt it repeats cost nothing.
WALL_TIME_SPENT_BEFORE_START = Failure(
    "deadline_exceeded", "wall_time_spent_before_start", True,
    "the start's wall time was spent before the execution could begin",
)


@dataclass(frozen=True)
class _Scratch:
    """The execution's own directories: the downloaded source, the output to upload, the stages' transient files."""

    source_path: Path
    output_root: Path
    work_dir: Path


@dataclass(frozen=True)
class _Plan:
    """What the probing stage settles before anything is downloaded: the source's facts, the renditions
    to encode, the room those may take together and the room the manifest may take."""

    facts: SourceFacts
    renditions: tuple[RenditionPlan, ...]
    allowance: OutputAllowance
    manifest_max_bytes: int


@dataclass(frozen=True)
class _Encoded:
    """What the transcoding stage hands to the package: the renditions and what the package is sized after."""

    source: EncodeSource
    largest_plan: RenditionPlan
    renditions: tuple[RenditionOutput, ...]
    manifest_max_bytes: int


@dataclass(frozen=True)
class _Generation:
    """The finished generation: the manifest, every file it lists, and the encoder that made them."""

    manifest: ManifestOutput
    master: ArtifactFile
    thumbnail: ThumbnailResult
    renditions: tuple[RenditionOutput, ...]
    encoder: Encoder

    @property
    def artifacts(self) -> tuple[ArtifactFile, ...]:
        """Exactly what the manifest lists, in its order: the master, the thumbnail if any, each rendition's files."""
        package = (self.master,) if self.thumbnail.artifact is None else (self.master, self.thumbnail.artifact)
        return package + tuple(artifact for rendition in self.renditions for artifact in rendition.artifacts)


def _media(renditions: Sequence[RenditionOutput]) -> Media:
    """The generation's media facts, computed as the manifest's own `media` block is (core/package.py)."""
    return Media(
        # The cut lets a rendition run up to one frame past an admitted 6 hours.
        duration_ms=min(max(rendition.duration_ms for rendition in renditions), CONTRACT_MAX_DURATION_MS),
        max_width=max(rendition.width for rendition in renditions),
        max_height=max(rendition.height for rendition in renditions),
        has_audio=renditions[0].has_audio,
        rendition_count=len(renditions),
    )


def _chained_to(error: BaseException) -> BaseException | None:
    """The error Python reports before this one: its cause, else the error it interrupted unless suppressed."""
    if error.__cause__ is not None:
        return error.__cause__
    return None if error.__suppress_context__ else error.__context__


def _stack_report(error: BaseException) -> str:
    """Where an unexpected error came from, without a word of what it says.

    The error's class name and its stack (file names, line numbers and source lines), then the same for
    each error it is chained to. No error's own text is part of it: that text can quote anything the
    error choked on (a URL with its query string, a header, a path).
    """
    links: list[str] = []
    seen: set[int] = set()
    link: BaseException | None = error
    while link is not None and id(link) not in seen and len(seen) < MAX_CHAINED_ERRORS:
        seen.add(id(link))
        links.append(f"{type(link).__name__}\n{''.join(traceback.format_tb(link.__traceback__))}")
        link = _chained_to(link)
    return "chained to ".join(links).rstrip("\n")


def _is_scratch_full(error: BaseException) -> bool:
    return isinstance(error, WorkerFailure) and (error.failure.error_class, error.failure.code) == (
        SCRATCH_FULL.error_class,
        SCRATCH_FULL.code,
    )


def _parallel_ending(failures: Sequence[BaseException]) -> tuple[BaseException | None, list[str]]:
    """What ends a parallel transcoding stage, of the failures its renditions recorded in order, and the stack
    report of every bug (anything but a WorkerFailure) that is not that ending, so that none goes unlogged.

    A full scratch disk first: it explains the others, and a sibling's removal can have freed the space for a
    moment, so that another rendition's free-disk check missed it. Otherwise the first failure recorded, whatever
    its kind: a later one may be what its stop caused, and a bug recorded after a final failure must not turn it
    into a retried one that would fail the same way. None when nothing failed.
    """
    if not failures:
        return None, []
    ending = next((failure for failure in failures if _is_scratch_full(failure)), failures[0])
    bug_reports = [
        _stack_report(failure)
        for failure in failures
        if failure is not ending and not isinstance(failure, WorkerFailure)
    ]
    return ending, bug_reports


def _is_passing_shortage(error: Exception) -> bool:
    """Whether a start failed for want of something of the worker's own (memory, a descriptor), which the
    next start would not meet again: the line core/job/ffmpeg_version.py draws for a failed start.

    A MemoryError, and any OSError but a FileNotFoundError or a PermissionError: a file that is missing
    or may not be read is the installation's, and every start meets it again.
    """
    if isinstance(error, MemoryError):
        return True
    return isinstance(error, OSError) and not isinstance(error, (FileNotFoundError, PermissionError))


def _errno_name(error: OSError) -> str:
    # The errno's symbolic name only: an OSError's own message may carry a path.
    return errno.errorcode.get(error.errno or 0, UNKNOWN_ERRNO_NAME)


def _shortage_name(error: Exception) -> str:
    """A shortage by its class and, for an OSError, its errno's symbolic name: never the error's own
    message or file name, which may carry a path."""
    name = type(error).__name__
    if not isinstance(error, OSError):
        return name
    return f"{name} ({_errno_name(error)})"


def _close_error_class(client: Any) -> str | None:
    """Close one storage client, if it has a close(): the class name of what that close raised, None
    when it raised nothing or the client has no close().

    The class name only: a client's error can quote its endpoint, and nothing else of it leaves here."""
    try:
        close = getattr(client, "close", None)
        if callable(close):
            close()
    except Exception as error:  # noqa: BLE001 - a client left open never changes the execution's result
        return type(error).__name__
    return None


def _scratch_failure(error: OSError) -> Failure:
    """The typed failure of an execution whose scratch directory could not be set up: a full disk is
    the module's own retryable resource_exhausted/scratch_full, any other OSError the retryable
    resource_exhausted/scratch_create_failed.

    None is final, a FileNotFoundError and a PermissionError included. The process start refuses a
    scratch root that does not exist, that the process may not write to and search, or in which a
    directory cannot be locked (core/job/config.py), so what is missing or refused here became so
    after that start, on this one worker: another worker's start does not meet it, and a final
    failure would cost the video.
    The detail names the errno, never the error's own text, which names the path. Nothing is logged
    here: whoever caught the error writes its line once that `except` block has ended (_make_scratch).
    """
    if error.errno in DISK_FULL_ERRNOS:
        return SCRATCH_FULL
    detail = make_detail(f"the execution's scratch directory could not be set up: {_errno_name(error)}")
    return Failure("resource_exhausted", "scratch_create_failed", True, detail)


def url_session() -> ClosableHttpSession:
    """The HTTP session one 2.2.0 execution reads its source's URLs through."""
    return RequestsSession(connections=URL_SESSION_CONNECTIONS)


def upload_session() -> AbandonableHttpSession:
    """The HTTP session of one lane of a 2.2.0 execution's upload (and of its stored result's PUT): made for each lane
    by the upload, cut when the lane's PUT is given up, closed at the upload's end."""
    return RequestsSession(connections=UPLOAD_SESSION_CONNECTIONS)


class JobRunner:
    """Runs claimed executions with one job configuration; `run` is a core.protocol.handler.JobRunner."""

    def __init__(
        self,
        job_settings: JobSettings,
        *,
        source_client_factory: Callable[[StorageProfile], Any] = storage_client,
        output_client_factory: Callable[[StorageProfile], Any] = upload_client,
        ffmpeg_version: Callable[[Deadline], str] = installed_ffmpeg_version,
        url_session_factory: Callable[[], ClosableHttpSession] = url_session,
        upload_session_factory: Callable[[], AbandonableHttpSession] = upload_session,
    ) -> None:
        """`source_client_factory` makes the S3 client the source is read with and `output_client_factory`
        the one the generation is stored with, each from an access profile; `ffmpeg_version` names the
        installed ffmpeg within the execution's deadline, which it is handed, or raises WorkerFailure
        when it cannot; `url_session_factory` makes the HTTP session one 2.2.0 execution reads its source
        through, and `upload_session_factory` the session of each lane of its upload."""
        if not isinstance(job_settings, JobSettings):
            raise TypeError("job_settings must be a JobSettings")
        given = (source_client_factory, output_client_factory, ffmpeg_version, url_session_factory,
                 upload_session_factory)
        if not all(callable(factory) for factory in given):
            raise TypeError(
                "source_client_factory, output_client_factory, ffmpeg_version, url_session_factory and "
                "upload_session_factory must be callable"
            )
        self._job_settings = job_settings
        self._source_client_factory = source_client_factory
        self._output_client_factory = output_client_factory
        self._ffmpeg_version = ffmpeg_version
        self._url_session_factory = url_session_factory
        self._upload_session_factory = upload_session_factory

    def run(self, claimed: ClaimedExecution, runtime: Runtime) -> SealedMessage:
        """Run the granted execution and return its sealed `transcode.result.completed` or `.failed`.

        The execution has what is left of its start's wall time: up to `claimed.wall_time_ends_at`, a
        reading of `runtime.monotonic`, so the time the claim took is already counted. With none left
        it does nothing and returns a failed result. Raises only for arguments of the wrong type and
        when the failed result itself cannot be built or sealed (a wiring bug).
        """
        if not isinstance(claimed, ClaimedExecution):
            raise TypeError("claimed must be a ClaimedExecution")
        if not isinstance(runtime, Runtime):
            raise TypeError("runtime must be a Runtime")
        return _Execution(
            claimed,
            runtime,
            self._job_settings,
            self._source_client_factory,
            self._output_client_factory,
            self._ffmpeg_version,
            self._url_session_factory,
            self._upload_session_factory,
        ).run()


class _Execution:
    """One execution on its way to its result; it remembers how far it came, for a failed result."""

    def __init__(
        self,
        claimed: ClaimedExecution,
        runtime: Runtime,
        job_settings: JobSettings,
        source_client_factory: Callable[[StorageProfile], Any],
        output_client_factory: Callable[[StorageProfile], Any],
        ffmpeg_version: Callable[[Deadline], str],
        url_session_factory: Callable[[], ClosableHttpSession],
        upload_session_factory: Callable[[], AbandonableHttpSession],
    ) -> None:
        self._dispatch = claimed.dispatch
        self._grant = claimed.grant
        self._runtime_id = claimed.runtime_id
        self._url_session_factory = url_session_factory
        self._upload_session_factory = upload_session_factory
        self._runtime = runtime
        self._job_settings = job_settings
        self._source_client_factory = source_client_factory
        self._output_client_factory = output_client_factory
        self._ffmpeg_version = ffmpeg_version
        # A reading of the runtime's clock is only ever compared with another reading of it: what is left
        # of the start's wall time is taken as a duration, and the Deadline (on time.monotonic) is built
        # once, from that duration. What is left is never taken as more than the dispatch's limit (it can
        # never truly be more), nor as less than can still be counted in milliseconds: an absurd reading
        # then gives an execution with at most its limit, or none, and never a number too large to
        # convert (OverflowError).
        limit_ms = claimed.dispatch.limits.max_wall_time_ms
        left_s = min(claimed.wall_time_ends_at - runtime.monotonic(), limit_ms / MS_PER_SECOND)
        left_ms = int(max(left_s, LEAST_COUNTABLE_S) * MS_PER_SECOND)
        self._wall_time_spent = left_ms < 1
        # Kept for a deadline failure's detail, in whole seconds rounded down: the dispatch's limit, and
        # what the start had spent of it by now (more than the limit when the claim overran it). None
        # where the reading lay so far back that what was left had to be taken as the least that can be
        # counted: the seconds would then count that bound (a number of some 300 digits), not the start.
        self._wall_time_limit_s = limit_ms // MS_PER_SECOND
        self._spent_before_start_s: int | None = (
            None if left_s <= LEAST_COUNTABLE_S else max(0, limit_ms - left_ms) // MS_PER_SECOND
        )
        # With no time left the execution ends at its first step, and its deadline is one that has passed.
        self._deadline = Deadline(time.monotonic()) if self._wall_time_spent else Deadline.after_ms(left_ms)
        self._progress = ProgressReporter(claimed, runtime)
        self._stage: str | None = None
        self._bytes_read = 0
        # True once the preflight read the source: every read was conditional on the recorded ETag.
        self._etag_observed = False
        self._encoder: Encoder | None = None
        self._refusal_diagnostics: tuple[Diagnostic, ...] = ()
        # The storage clients this execution made, closed when it ends.
        self._clients: list[Any] = []
        self._output_client: Any = None
        self._scratch_root: Path | None = None
        # The descriptor the lock on the scratch directory lives on, while the execution holds it.
        self._scratch_lock: int | None = None
        # Of a 2.2.0 execution only, once made: its capability client, heartbeat, session and source.
        self._by_urls = claimed.dispatch.protocol_version == CAPABILITY_PROTOCOL_VERSION
        self._capabilities: CapabilityClient | None = None
        self._heartbeat: Heartbeat | None = None
        self._url_session: ClosableHttpSession | None = None
        self._url_source: UrlRangeSource | None = None

    def run(self) -> SealedMessage:
        try:
            result = self._ending()
            self._grant.drop_media_key()
            # The work is over: from here to the report, a 2.2.0 execution sends one exchange more at most (its stored
            # result's), and waits for no retry and no heartbeat's backoff.
            if self._capabilities is not None:
                self._capabilities.end()
            self._store_result(result)
            return result
        finally:
            # Drop the key even when building the terminal result raised.
            self._grant.drop_media_key()
            self._end_capabilities()
            self._close_clients()
            self._remove_scratch()

    def _store_result(self, result: SealedMessage) -> None:
        """Best effort before the handler reports: never replace or reseal a terminal message."""
        try:
            if self._deadline.expired():
                return
            if self._by_urls:
                self._store_result_by_url(result)
                return
            # A failed execution may have ended before either client was made. Only the output's
            # profile is needed here; failure of the source or the scratch disk must not prevent this.
            if self._output_client is None:
                access = self._runtime.settings.storage_profile(self._dispatch.output.credential_ref)
                self._output_client = self._client(SIDE_OUTPUT, self._output_client_factory, access)
            upload_result(
                self._output_client,
                bucket=self._dispatch.output.bucket,
                prefix=self._grant.output_prefix,
                result=result,
                deadline=self._deadline,
            )
        except Exception as error:  # noqa: BLE001 - a stored result never costs the terminal report
            error_class = type(error).__name__
        else:
            return
        # Outside the handler: even a failing log must not expose the storage error's own text.
        logger.warning("the terminal result could not be stored: %s", error_class)

    def _store_result_by_url(self, result: SealedMessage) -> None:
        """A 2.2.0 execution's stored result: nothing without a client, a session, or a stage it reached."""
        if self._capabilities is None or self._url_session is None:
            return
        upload_result_by_url(self._capabilities, self._upload_session_factory, result=result, deadline=self._deadline)

    def _ending(self) -> SealedMessage:
        execution_id = self._grant.identity.execution_id
        bug_report: str | None = None
        try:
            return self._completed(self._stored_generation())
        except WorkerFailure as ended:
            failure = ended.failure
        except Exception as error:  # noqa: BLE001 - a bug still ends the execution with a result
            # Only what the bug's log line says is kept past this block: the class and the stack say
            # where. No `exc_info`, and not the error: a traceback ends with the error's own text.
            bug_report = _stack_report(error)
            failure = Failure("internal_error", "unexpected_error", True, make_detail(type(error).__name__))
        lost = None if self._capabilities is None else self._capabilities.lost()
        if lost is not None:
            # A stage the lost authority stopped (a bounded process killed, a request refused) fails with whatever
            # it makes of that; the execution ends because its authority did.
            failure = lost.failure
        if bug_report is not None:
            # Logged here, after the `except` block has ended: a log handler that fails on this line
            # has Python's logging print every error its failure is chained to, which inside the block
            # would be the bug, with its own text.
            logger.error("execution %s ended on an unexpected %s", execution_id, bug_report)
        failure = self._with_the_time_spent_before_start(failure)
        logger.warning(
            "execution %s failed at stage %s: %s/%s", execution_id, self._stage, failure.error_class, failure.code
        )
        return self._failed(failure)

    def _with_the_time_spent_before_start(self, failure: Failure) -> Failure:
        """A deadline failure, its detail followed by how much of the start's wall time was gone before
        the execution began; every other failure as it is.

        Whatever ran out of time (a stage, a transfer, the ffmpeg check, or the start before the execution
        could begin), the two numbers tell a limit that is too small for the job from a start whose claim
        took most of it. (Where a stage's own budget ran out with wall time left, the code names that
        budget, and the numbers only show that the wall time was not what ran out.) The failure's own
        detail is never cut: one that leaves no room for the numbers within what a detail may hold stays
        as it is. So does every failure of a start whose wall time, by the reading it was given, ended
        too far back to be counted: there is no number of seconds to tell.
        """
        if failure.error_class != DEADLINE_EXCEEDED_CLASS or self._spent_before_start_s is None:
            return failure
        detail = SPENT_BEFORE_START_DETAIL.format(
            detail=failure.detail, spent_s=self._spent_before_start_s, limit_s=self._wall_time_limit_s
        )
        if len(detail) > DETAIL_MAX_CHARS:
            return failure
        return replace(failure, detail=detail)

    # --- the stages --------------------------------------------------------------------------------

    def _stored_generation(self) -> _Generation:
        """Every stage in order; returns once the generation and its manifest are stored."""
        if self._wall_time_spent:
            # Before anything else: no profile is looked up, no client made, nothing read, written or reported.
            raise WorkerFailure(WALL_TIME_SPENT_BEFORE_START)
        if self._by_urls:
            return self._stored_generation_by_urls()
        source_access, output_access = self._storage_profiles()
        profile = self._media_profile()
        self._require_grant_key_fits()
        encoder = self._identified_encoder(profile)
        source = self._source(self._client(SIDE_SOURCE, self._source_client_factory, source_access))
        self._output_client = self._client(SIDE_OUTPUT, self._output_client_factory, output_access)
        # The preflight makes its own reads of the source: this holds each of them to the execution's
        # deadline while it is in flight, as the download and the upload hold theirs.
        plan = self._probe(DeadlineSource(source, self._deadline), profile)
        scratch = self._download(source)
        encoded = self._transcode(scratch, plan, profile)
        generation = self._finalize(scratch, encoded, profile, encoder)
        self._upload(self._output_client, scratch, generation)
        return generation

    def _stored_generation_by_urls(self) -> _Generation:
        """Every stage of a 2.2.0 execution in order, each bounded process stopped once the authority is lost."""
        self._start_capabilities()
        with stopped_when(self._authority_lost):
            profile = self._media_profile()
            self._require_grant_key_fits()
            encoder = self._identified_encoder(profile)
            source = self._url_range_source()
            plan = self._probe(DeadlineSource(source, self._deadline), profile)
            self._capabilities_of().set_media_duration(plan.facts.duration_ms)
            scratch = self._download(source)
            encoded = self._transcode(scratch, plan, profile)
            generation = self._finalize(scratch, encoded, profile, encoder)
            self._upload_by_urls(scratch, generation)
        return generation

    def _start_capabilities(self) -> None:
        runtime = self._runtime
        self._capabilities = CapabilityClient(
            dispatch=self._dispatch,
            grant=self._grant,
            runtime_id=self._runtime_id,
            settings=runtime.settings,
            transport=runtime.transport,
            clock=runtime.clock,
            monotonic=runtime.monotonic,
            sleep=runtime.sleep,
            new_message_id=runtime.new_uuid,
            time_left=self._deadline.remaining_s,
        )
        self._url_session = self._url_session_factory()
        self._heartbeat = Heartbeat(self._capabilities)
        self._heartbeat.start()

    def _capabilities_of(self) -> CapabilityClient:
        if self._capabilities is None:
            raise RuntimeError("the capability client of a 2.2.0 execution is made before its first stage")
        return self._capabilities

    def _authority_lost(self) -> bool:
        return self._capabilities is not None and self._capabilities.lost() is not None

    def _url_range_source(self) -> UrlRangeSource:
        capabilities, located = self._capabilities_of(), self._dispatch.source
        if self._url_session is None:
            raise RuntimeError("the session of a 2.2.0 execution is made with its capability client")

        def fresh_url() -> GrantedUrl:
            answer = capabilities.ask(capabilities.stage or STAGE_PROBING, source=True)
            if answer.source is None:
                raise RuntimeError("an accepted answer to a source request carries the source URL")
            return answer.source

        self._url_source = UrlRangeSource(
            self._url_session,
            size_bytes=located.size_bytes,
            etag=located.etag,
            stop_line=stop_line_within(self._deadline.remaining_s),
            monotonic=capabilities.monotonic,
            ask_url=fresh_url,
            require_authority=capabilities.raise_if_lost,
        )
        return self._url_source

    def _end_capabilities(self) -> None:
        """Stop the heartbeat (bounded) and close the session; nothing of a 2.0.0 execution."""
        if self._heartbeat is not None:
            self._heartbeat.stop()
        if self._url_session is not None:
            error_class = _close_error_class(self._url_session)
            if error_class is not None:
                logger.warning("the execution's HTTP session could not be closed: %s", error_class)

    def _enter(self, stage: str) -> None:
        self._stage = stage
        logger.info("execution %s: %s", self._grant.identity.execution_id, stage)
        if self._by_urls:
            self._report_stage(stage)
        self._progress.stage_started(stage)

    def _report_stage(self, stage: str) -> None:
        """A 2.2.0 stage begins with one request reporting it; `probing`'s asks for the source's read URL as well."""
        capabilities = self._capabilities_of()
        capabilities.raise_if_lost()
        answer: CapabilityAnswer = capabilities.ask(stage, source=stage == STAGE_PROBING)
        if answer.source is not None and self._url_source is not None:
            self._url_source.use(answer.source)

    def _storage_profiles(self) -> tuple[StorageProfile, StorageProfile]:
        """The access profiles of the source and of the output, both resolved before either is used (README 7)."""
        settings = self._runtime.settings
        try:
            return (
                settings.storage_profile(self._dispatch.source.credential_ref),
                settings.storage_profile(self._dispatch.output.credential_ref),
            )
        except UnknownCredentialRef as unknown:
            # A credential_ref is a name the contract's schema bounds, never a secret.
            detail = make_detail(f"no storage profile is configured for the credential_ref {unknown.credential_ref}")
            raise WorkerFailure(
                Failure(UnknownCredentialRef.ERROR_CLASS, UnknownCredentialRef.ERROR_CODE, False, detail)
            ) from None

    def _media_profile(self) -> MediaProfile:
        named = self._dispatch.profile
        profile = supported_profile(named.id, named.version, named.sha256)
        if profile is None:
            raise WorkerFailure(UNSUPPORTED_PROFILE)
        return profile

    def _require_grant_key_fits(self) -> None:
        """Defence in depth: the validator already checked the grant against the dispatch's encryption (S31)."""
        encryption, grant = self._dispatch.encryption, self._grant
        if encryption.mode == ENCRYPTION_AES_128:
            key = grant.media_key
            fits = isinstance(key, bytes) and len(key) == KEY_BYTES and grant.media_key_id == encryption.media_key_id
        else:
            fits = grant.media_key is None
        if not fits:
            raise WorkerFailure(GRANT_KEY_MISMATCH)

    def _identified_encoder(self, profile: MediaProfile) -> Encoder:
        """What encodes this execution; kept, so that a failed result names it too."""
        encoder = Encoder(
            image_digest=self._job_settings.image_digest,
            ffmpeg_version=self._ffmpeg_version(self._deadline),
            video_encoder=profile.encode.video_encoder,
            preset=profile.encode.encoder_preset,
        )
        self._encoder = encoder
        return encoder

    def _client(self, side: str, factory: Callable[[StorageProfile], Any], access: StorageProfile) -> Any:
        """The S3 client of one side (the source's or the output's), made before the first stage: making
        one sends no request, and a profile no client can be made of must not cost a download and an encode.

        Whatever the factory raises ends the execution typed, by the question core/job/ffmpeg_version.py
        asks of a failed start: would the next start, on a healthy host, meet it again? A passing shortage
        of the worker's own (no memory, no descriptor left: _is_passing_shortage) would not, and is a
        retryable resource_exhausted/storage_client_start_failed. Everything else would, a missing or
        unreadable file included, and is configuration_error/storage_client_unavailable, not retryable.
        """
        try:
            client = factory(access)
        except Exception as error:  # noqa: BLE001 - whatever the factory raises, the execution ends typed
            shortage = _is_passing_shortage(error)
            # The class name only, and a shortage's errno by its symbolic name, in the log and in the
            # result: such an error's own text can quote the endpoint. Nothing else of it is kept.
            named = _shortage_name(error) if shortage else type(error).__name__
        else:
            self._clients.append(client)
            return client
        # Logged and raised here, after the `except` block has ended: the factory's error is then
        # neither what a failing log handler's report is chained to nor the failure's context.
        detail = make_detail(f"the {side} storage client could not be made: {named}")
        if shortage:
            logger.warning("%s", detail)
            failure = Failure("resource_exhausted", "storage_client_start_failed", True, detail)
        else:
            logger.error("%s", detail)
            failure = Failure("configuration_error", "storage_client_unavailable", False, detail)
        raise WorkerFailure(failure)

    def _source(self, client: Any) -> S3RangeSource:
        located = self._dispatch.source
        return S3RangeSource(
            client,
            bucket=located.bucket,
            key=located.object_key,
            size_bytes=located.size_bytes,
            etag=located.etag,
        )

    def _probe(self, source: RangeSource, profile: MediaProfile) -> _Plan:
        self._enter(STAGE_PROBING)
        limits = self._dispatch.limits
        preflight = run_preflight(
            source,
            profile=profile,
            limits=RequestLimits(
                max_source_bytes=limits.max_source_bytes, max_source_duration_ms=limits.max_source_duration_ms
            ),
            deadline=self._deadline,
        )
        self._bytes_read = preflight.read.bytes_read
        self._etag_observed = True
        decision = preflight.decision
        if not decision.admissible:
            # The first refusal is the failure; the Hub still learns the others, as far as a result holds them.
            self._refusal_diagnostics = tuple(
                Diagnostic(code=refusal.code, detail=make_detail(refusal.detail))
                for refusal in decision.refusals[1 : 1 + CONTRACT_MAX_DIAGNOSTICS]
            )
            raise WorkerFailure(decision.refusals[0])
        return self._planned(preflight.facts, profile)

    def _planned(self, facts: SourceFacts, profile: MediaProfile) -> _Plan:
        """The renditions and their room, from the facts and the limits alone: whatever cannot be planned
        or does not fit fails here, in the probing stage, before the source is downloaded."""
        dispatch = self._dispatch
        renditions = plan_renditions(
            facts.video_streams[0],
            has_audio=bool(facts.audio_streams),
            requested=dispatch.renditions,
            profile=profile,
        )
        job = OutputAllowance.for_job(
            max_output_bytes=dispatch.limits.max_output_bytes,
            max_artifact_count=dispatch.limits.max_artifact_count,
            source_size_bytes=dispatch.source.size_bytes,
            profile=profile,
        )
        plan = _Plan(
            facts=facts,
            renditions=renditions,
            allowance=reserve_package(job, profile),
            manifest_max_bytes=manifest_max_bytes(job.max_artifacts),
        )
        self._progress.renditions_planned(len(renditions))
        return plan

    def _download(self, source: RangeSource) -> _Scratch:
        self._enter(STAGE_DOWNLOADING)
        scratch = self._make_scratch()
        probed_bytes = self._bytes_read

        def downloaded(total_bytes: int) -> None:
            # The download reads again what the preflight read, so their sum would count those bytes
            # twice: the larger of the two never does.
            self._bytes_read = max(probed_bytes, total_bytes)
            self._progress.downloaded(total_bytes, source.size_bytes)

        download_source(
            source,
            destination=scratch.source_path,
            deadline=self._deadline,
            sleep=self._runtime.sleep,
            on_bytes=downloaded,
        )
        return scratch

    def _make_scratch(self) -> _Scratch:
        """The execution's own directory, locked as soon as it is made (core/job/scratch.py), and the
        three inside it. An OSError on the way, a lock that is not free included, ends the execution
        typed (_scratch_failure), never as a bug, and what was made by then is removed with the rest."""
        try:
            root = Path(tempfile.mkdtemp(prefix=scratch_prefix(), dir=self._job_settings.scratch_root))
            # Recorded before anything is made inside it, so the cleanup finds it whatever fails next.
            self._scratch_root = root
            self._scratch_lock = hold_scratch_lock(root)
            scratch = _Scratch(
                source_path=root / SOURCE_DIR_NAME / SOURCE_FILE_NAME,
                output_root=root / OUTPUT_DIR_NAME,
                work_dir=root / WORK_DIR_NAME,
            )
            for directory in (scratch.source_path.parent, scratch.output_root, scratch.work_dir):
                directory.mkdir()
        except OSError as error:
            # Kept past this block: the failure, and the two names its log line tells. Not the error,
            # whose own text names the path.
            failure, error_class, errno_name = _scratch_failure(error), type(error).__name__, _errno_name(error)
        else:
            return scratch
        # Logged and raised here, after the `except` block has ended (see _ending).
        logger.warning("the execution's scratch directory could not be set up: %s errno=%s", error_class, errno_name)
        raise WorkerFailure(failure)

    def _transcode(self, scratch: _Scratch, plan: _Plan, profile: MediaProfile) -> _Encoded:
        self._enter(STAGE_TRANSCODING)
        # From the stage's first step on: whatever fails once the stage has begun, before the first
        # encode included, the key is dropped as the stage ends.
        try:
            source = EncodeSource.from_facts(scratch.source_path, plan.facts, profile)
            # In parallel only where every rendition can be given its own room up front, within the job's
            # allowance and the scratch disk's free space (core/job/reservation.py): its output monitor then
            # stops it at that room, so no rendition takes space another one reserved, and no rendition's
            # free-disk check depends on a failed sibling's removal. Otherwise one at a time, each taking
            # what the earlier ones left.
            reservations = tuple(
                rendition_reservation(planned, profile, source.duration_ms) for planned in plan.renditions
            )
            mode = encode_mode(reservations, plan.allowance, scratch_free_bytes(scratch.output_root))
            logger.info("execution %s: renditions %s", self._grant.identity.execution_id, mode.reason)
            if mode.parallel:
                renditions = self._encoded_in_parallel(source, plan, profile, scratch, reservations)
            else:
                renditions = self._encoded_in_turn(source, plan, profile, scratch)
        finally:
            # Every encode and its own checks are done, or the stage failed: nothing needs the key again.
            # In parallel, every rendition's thread has ended by now, so no ffmpeg still needs the key.
            self._grant.drop_media_key()
        return _Encoded(
            source=source,
            largest_plan=plan.renditions[0],
            renditions=renditions,
            manifest_max_bytes=plan.manifest_max_bytes,
        )

    def _encoded_in_turn(
        self, source: EncodeSource, plan: _Plan, profile: MediaProfile, scratch: _Scratch
    ) -> tuple[RenditionOutput, ...]:
        """The renditions one at a time, in plan order, each within what the earlier ones left."""
        renditions: list[RenditionOutput] = []
        allowance = plan.allowance
        for planned in plan.renditions:
            output = encode_rendition(
                source,
                planned,
                profile=profile,
                output_root=scratch.output_root,
                work_dir=scratch.work_dir,
                media_key=self._grant.media_key,
                allowance=allowance,
                deadline=self._deadline,
            )
            allowance = allowance.after(output)
            renditions.append(output)
            self._progress.rendition_done()
        return tuple(renditions)

    def _encoded_in_parallel(
        self,
        source: EncodeSource,
        plan: _Plan,
        profile: MediaProfile,
        scratch: _Scratch,
        reservations: tuple[OutputAllowance, ...],
    ) -> tuple[RenditionOutput, ...]:
        """The renditions at once, MAX_PARALLEL_RENDITIONS at most, each within its own reservation; returned in
        plan order.

        Each thread runs in a copy of this thread's context, so the stop checks this thread runs inside (a
        2.2.0 execution's lost authority, core/bounded_process.py stopped_when()) stop its ffmpeg as they
        would here; and inside one more: a sibling's failure. A rendition still waiting for a thread when a
        sibling has failed, or the authority was lost, never starts. The first failure stops the others, and
        ends the stage once every thread has ended (_parallel_ending): a failure the stop caused is recorded
        after the one that set it, so it is never the first. Progress is reported from this thread, as each
        rendition ends. What this thread itself raises (an interrupt, a thread that could not be started)
        stops the renditions and propagates once they have ended.
        """
        media_key = self._grant.media_key
        sibling_failed = threading.Event()
        failures_lock = threading.Lock()
        # Every failure, in the order it was recorded.
        failures: list[BaseException] = []

        def encoded(planned: RenditionPlan, reservation: OutputAllowance) -> RenditionOutput | None:
            # A rendition that waited for a thread starts no ffmpeg once the stage is ending: a sibling's
            # failure is already recorded, and a lost authority is recorded here, as the failure it is.
            if sibling_failed.is_set():
                return None
            try:
                if self._capabilities is not None:
                    self._capabilities.raise_if_lost()
                with stopped_when(sibling_failed.is_set):
                    return encode_rendition(
                        source,
                        planned,
                        profile=profile,
                        output_root=scratch.output_root,
                        work_dir=scratch.work_dir,
                        media_key=media_key,
                        allowance=reservation,
                        deadline=self._deadline,
                    )
            except BaseException as error:  # noqa: BLE001 - recorded, and raised on the job's thread
                with failures_lock:
                    failures.append(error)
                # Set once the failure is recorded: a failure the stop causes is recorded after it.
                sibling_failed.set()
                return None

        outputs: list[RenditionOutput | None] = [None] * len(plan.renditions)
        workers = min(len(plan.renditions), MAX_PARALLEL_RENDITIONS)
        pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix=RENDITION_THREAD_PREFIX)
        try:
            try:
                # One copy of this thread's context for each rendition: a context runs in one thread at a time.
                pending = {
                    pool.submit(contextvars.copy_context().run, encoded, planned, reservation): index
                    for index, (planned, reservation) in enumerate(zip(plan.renditions, reservations))
                }
                for future in as_completed(pending):
                    output = future.result()
                    outputs[pending[future]] = output
                    if output is not None:
                        self._progress.rendition_done()
            except BaseException:
                # This thread itself was interrupted: no rendition goes on past the stage, and none starts.
                sibling_failed.set()
                raise
            finally:
                pool.shutdown(wait=True)
            ending, unraised_bugs = _parallel_ending(failures)
        finally:
            # Let go of every recorded failure on every way out: each one's stack holds an encode's frame,
            # which holds the media key.
            failures.clear()
        execution_id = self._grant.identity.execution_id
        for bug_report in unraised_bugs:
            # Logged here, where no `except` block is open (see _ending); the bug that ends the stage, if one
            # does, is logged by _ending.
            logger.error("execution %s: a rendition ended on an unexpected %s", execution_id, bug_report)
        if ending is not None:
            try:
                raise ending
            finally:
                del ending
        if any(output is None for output in outputs):
            raise RuntimeError("a rendition neither ended with an output nor recorded a failure")
        return tuple(output for output in outputs if output is not None)

    def _finalize(
        self, scratch: _Scratch, encoded: _Encoded, profile: MediaProfile, encoder: Encoder
    ) -> _Generation:
        self._enter(STAGE_FINALIZING)
        dispatch, identity = self._dispatch, self._grant.identity
        named_profile, encryption = dispatch.profile, dispatch.encryption
        thumbnail = make_thumbnail(
            encoded.source,
            encoded.largest_plan,
            profile=profile,
            output_root=scratch.output_root,
            work_dir=scratch.work_dir,
            deadline=self._deadline,
        )
        master = write_master_playlist(encoded.renditions, output_root=scratch.output_root)
        manifest = write_manifest(
            identity=ManifestIdentity(
                org_uuid=identity.org_uuid,
                video_uuid=identity.video_uuid,
                source_id=dispatch.source.source_id,
                attempt_id=identity.attempt_id,
                dispatch_id=identity.dispatch_id,
                execution_id=identity.execution_id,
            ),
            profile_ref=ProfileRef(id=named_profile.id, version=named_profile.version, sha256=named_profile.sha256),
            profile=profile,
            encryption=EncryptionRef(mode=encryption.mode, media_key_id=encryption.media_key_id),
            requested_renditions=dispatch.renditions,
            renditions=encoded.renditions,
            master=master,
            thumbnail=thumbnail,
            created_at=self._runtime.clock(),
            output_root=scratch.output_root,
            max_bytes=encoded.manifest_max_bytes,
        )
        self._require_valid_manifest(scratch.output_root / manifest.path)
        generation = _Generation(
            manifest=manifest, master=master, thumbnail=thumbnail, renditions=encoded.renditions, encoder=encoder
        )
        self._require_valid_result(generation)
        return generation

    def _require_valid_manifest(self, manifest_path: Path) -> None:
        """The manifest's self-check: the worker's own validator must accept the file before anything is uploaded."""
        dispatch, identity = self._dispatch, self._grant.identity
        context = TrustedContext.from_dict(
            {
                "context_version": messages.CONTEXT_VERSION,
                "role": Role.WORKER_SENDER.value,
                "channel": Channel.STORAGE.value,
                "accepted_manifest_versions": [MANIFEST_VERSION],
                "accepted_message_kinds": [MessageKind.GENERATION_MANIFEST.value],
                "expect": {
                    "org_uuid": identity.org_uuid,
                    "video_uuid": identity.video_uuid,
                    "attempt_id": identity.attempt_id,
                    "dispatch_id": identity.dispatch_id,
                    "execution_id": identity.execution_id,
                    "source_id": dispatch.source.source_id,
                    "profile": dispatch.profile.to_dict(),
                    "encryption": dispatch.encryption.to_dict(),
                    "renditions": list(dispatch.renditions),
                    "max_artifact_count": dispatch.limits.max_artifact_count,
                },
            }
        )
        verdict = pipeline.validate(manifest_path.read_bytes(), context)
        if verdict.accepted:
            return
        # The layer and the reason only: the pointer and the manifest's content stay here.
        refused_at = f"{verdict.layer.value}/{verdict.reason.value}"  # type: ignore[union-attr]
        raise WorkerFailure(
            Failure(
                "internal_error", "manifest_self_check_failed", False,
                f"the worker's validator refuses the manifest it wrote at {refused_at}",
            )
        )

    def _require_valid_result(self, generation: _Generation) -> None:
        """The completed result's self-check, before anything is uploaded: the result is built and sealed
        once with what is known now, and dropped (it is not sent, and nothing says the execution
        completed). One the worker's own validator refuses ends the execution here, in the finalizing
        stage, with nothing stored. The result that is returned is built anew once the generation is
        stored, with its own message id and send time (_completed)."""
        self._sealed_completed(generation)

    def _upload(self, client: Any, scratch: _Scratch, generation: _Generation) -> None:
        self._enter(STAGE_UPLOADING)
        manifest = generation.manifest
        generation_bytes = manifest.total_bytes + manifest.size_bytes

        def uploaded(total_bytes: int) -> None:
            self._progress.uploaded(total_bytes, generation_bytes)

        upload_generation(
            client,
            bucket=self._dispatch.output.bucket,
            prefix=self._grant.output_prefix,
            output_root=scratch.output_root,
            artifacts=generation.artifacts,
            manifest=manifest,
            deadline=self._deadline,
            sleep=self._runtime.sleep,
            on_bytes=uploaded,
        )

    def _upload_by_urls(self, scratch: _Scratch, generation: _Generation) -> None:
        self._enter(STAGE_UPLOADING)
        manifest = generation.manifest
        generation_bytes = manifest.total_bytes + manifest.size_bytes

        def uploaded(total_bytes: int) -> None:
            self._progress.uploaded(total_bytes, generation_bytes)

        upload_generation_by_urls(
            self._capabilities_of(),
            self._upload_session_factory,
            prefix=self._grant.output_prefix,
            output_root=scratch.output_root,
            artifacts=generation.artifacts,
            manifest=manifest,
            deadline=self._deadline,
            sleep=self._runtime.sleep,
            on_bytes=uploaded,
        )

    # --- the two endings ---------------------------------------------------------------------------

    def _source_read(self) -> SourceRead:
        located = self._dispatch.source
        # How much of the object was read, not how often: the preflight and the download read the same
        # bytes, and the contract bounds `bytes_read` by the largest source's size.
        bytes_read = min(self._bytes_read, located.size_bytes)
        return SourceRead(source_id=located.source_id, bytes_read=bytes_read, etag_observed=located.etag)

    def _source_observed(self, failure: Failure) -> SourceRead | None:
        """What a failed result says was read of the source: nothing before the preflight read it, and
        nothing when the failure is that the object was no longer the recorded one. The recorded ETag is
        then not the one observed, and the result claims no observation."""
        if not self._etag_observed or (failure.error_class, failure.code) == SOURCE_CHANGED:
            return None
        return self._source_read()

    def _completed(self, generation: _Generation) -> SealedMessage:
        """The completed result of a generation that is stored, and the one line that says so."""
        sealed = self._sealed_completed(generation)
        manifest = generation.manifest
        logger.info(
            "execution %s completed: %d artifacts, %d bytes",
            self._grant.identity.execution_id, manifest.artifact_count, manifest.total_bytes,
        )
        return sealed

    def _sealed_completed(self, generation: _Generation) -> SealedMessage:
        """A completed result of `generation`, built now (a new message id, the send time of this
        moment) and sealed; one the worker's own validator refuses is a typed failure."""
        dispatch, grant, settings = self._dispatch, self._grant, self._runtime.settings
        manifest = generation.manifest
        now = self._runtime.clock()
        thumbnail_diagnostic = generation.thumbnail.diagnostic
        message = messages.result_completed(
            protocol_version=dispatch.protocol_version,
            message_id=self._runtime.new_uuid(),
            sent_at=now,
            key_id=settings.worker_to_hub_key_id,
            identity=grant.identity,
            generation_id=grant.generation_id,
            manifest=ManifestLocator(
                location_id=grant.output_location_id,
                path=manifest.path,
                sha256=manifest.sha256,
                size_bytes=manifest.size_bytes,
                artifact_count=manifest.artifact_count,
                total_bytes=manifest.total_bytes,
            ),
            source=self._source_read(),
            profile=dispatch.profile,
            media=_media(generation.renditions),
            encoder=generation.encoder,
            diagnostics=() if thumbnail_diagnostic is None else (thumbnail_diagnostic,),
        )
        context = messages.worker_sender_context(
            MessageKind.TRANSCODE_RESULT_COMPLETED,
            grant.identity,
            settings=replace(settings, accepted_protocol_versions=(dispatch.protocol_version,)),
            now=now,
            source_id=dispatch.source.source_id,
            output_location_id=grant.output_location_id,
            profile=dispatch.profile,
        )
        try:
            return seal_message(message, context, settings=settings)
        except SelfCheckFailed as refused:
            # Its text is the outbox's own: the kind, the layer and the reason, nothing of the message.
            raise WorkerFailure(
                Failure("internal_error", "result_self_check_failed", False, make_detail(str(refused)))
            ) from None

    def _failed(self, failure: Failure) -> SealedMessage:
        dispatch, grant, settings = self._dispatch, self._grant, self._runtime.settings
        now = self._runtime.clock()
        message = messages.result_failed(
            protocol_version=dispatch.protocol_version,
            message_id=self._runtime.new_uuid(),
            sent_at=now,
            key_id=settings.worker_to_hub_key_id,
            identity=grant.identity,
            failure=failure,
            stage=self._stage,
            source=self._source_observed(failure),
            encoder=self._encoder,
            diagnostics=self._refusal_diagnostics,
        )
        context = messages.worker_sender_context(
            MessageKind.TRANSCODE_RESULT_FAILED,
            grant.identity,
            settings=replace(settings, accepted_protocol_versions=(dispatch.protocol_version,)),
            now=now,
            source_id=dispatch.source.source_id,
        )
        return seal_message(message, context, settings=settings)

    def _close_clients(self) -> None:
        """Close the storage clients this execution made, best effort: one without a close() is left
        alone, and a close that fails is logged by its class name and changes nothing.

        None is closed once the process has abandoned a storage request (core/job/storage.py
        abandoned_requests()): such a request may still be using a client, and the process is on its
        way out (the entry point then asks for a fresh worker).
        """
        if abandoned_requests() > 0:
            return
        for client in self._clients:
            error_class = _close_error_class(client)
            if error_class is not None:
                # The class name only: a client's error can quote its endpoint. Logged here, once the
                # `except` block that caught that error has ended (see _ending).
                logger.warning("a storage client could not be closed: %s", error_class)

    def _remove_scratch(self) -> None:
        if self._scratch_root is None:
            return
        error_class: str | None = None
        try:
            shutil.rmtree(self._scratch_root)
        except Exception as error:  # noqa: BLE001 - a leftover directory never changes the execution's result
            # The class name only is kept past this block: the error's own text names the path.
            error_class = type(error).__name__
        if error_class is not None:
            # Logged here, after the `except` block has ended (see _ending).
            logger.warning("the execution's scratch directory could not be removed: %s", error_class)
        # Only now: until the directory is gone, its lock keeps another process's removal of leftovers
        # off it. A directory that could not be removed is from here on a leftover like any other.
        if self._scratch_lock is not None:
            release_scratch_lock(self._scratch_lock)
            self._scratch_lock = None
