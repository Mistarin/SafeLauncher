"""Bounded, deduplicated request scheduling for remote resources.

This module is intentionally independent from Qt and transport clients. A
loader receives a cooperative :class:`CancellationToken` and returns a parsed
value. The manager owns scheduling, retries, cancellation, and generation
ordering; callers receive a :class:`ResourceResult` through a Future or a
listener.
"""

from __future__ import annotations

import queue
import heapq
import random
import threading
import time
import uuid
from concurrent.futures import Future
from dataclasses import dataclass, replace
from typing import Callable, Iterable

from core.logger import get_logger
from core.request_contracts import (
    CancellationToken,
    RequestCancelled,
    RequestKey,
    RequestPriority,
    RequestSpec,
    RequestTimeout,
    RetryPolicy,
    ResourceResult,
    ResourceStatus,
    resource_status_for_error,
)
from core.resource_cache import CacheEntry, ResourceCache
from typing import Any


logger = get_logger("RequestManager")


@dataclass(frozen=True, slots=True)
class RequestHandle:
    """The caller-facing handle for one scheduled request."""

    key: RequestKey
    request_id: str
    generation: int
    future: Future
    _cancel: Callable[[], bool]
    _cancel_with_reason: Callable[[str], bool] | None = None

    def cancel(self, reason: str = "caller") -> bool:
        if self._cancel_with_reason is not None:
            return self._cancel_with_reason(reason)
        return self._cancel()


@dataclass
class _RequestRecord:
    spec: RequestSpec
    request_id: str
    token: CancellationToken
    future: Future
    sequence: int
    queued_at: float
    queued: bool = True
    started_at: float = 0.0
    cancellation_reason: str = "caller"


@dataclass
class _ProjectionRecord:
    """Lifecycle state for a manager-owned derived resource."""

    key: RequestKey
    source: RequestHandle
    request_id: str
    generation: int
    future: Future
    mapper: Callable[[object], object]
    unsubscribe: Callable[[], None] | None = None
    active: bool = True


class RequestManager:
    """Schedule bounded background work with deduplication and retries."""

    def __init__(
        self,
        max_workers: int = 4,
        *,
        offline_check: Callable[[], bool] | None = None,
        cache: ResourceCache | None = None,
        sleep: Callable[[float], None] = time.sleep,
        random_value: Callable[[], float] = random.random,
        service_limits: dict[str, int] | None = None,
    ) -> None:
        if max_workers < 1:
            raise ValueError("max_workers must be at least 1")
        self.max_workers = int(max_workers)
        self._service_limits = {
            "artwork": min(3, self.max_workers),
            "steam": min(3, self.max_workers),
            "cloud": min(2, self.max_workers),
            "profile": min(2, self.max_workers),
            "achievements": min(2, self.max_workers),
        }
        if service_limits is not None:
            for name, limit in service_limits.items():
                service_name = str(name).strip().lower()
                if not service_name or int(limit) < 1:
                    raise ValueError("service limits require a name and positive limit")
                self._service_limits[service_name] = min(self.max_workers, int(limit))
        self._service_active: dict[str, int] = {}
        self._offline_check = offline_check or (lambda: False)
        self.cache = cache
        self._sleep = sleep
        self._interruptible_sleep = sleep is time.sleep
        self._random_value = random_value
        self._foreground_queue: queue.PriorityQueue[tuple[int, int, _RequestRecord]] = queue.PriorityQueue()
        self._background_queue: queue.PriorityQueue[tuple[int, int, _RequestRecord]] = queue.PriorityQueue()
        self._background_workers_limit = max(1, min(2, self.max_workers - 1))
        self._background_workers_active = 0
        self._condition = threading.Condition()
        self._active: dict[RequestKey, _RequestRecord] = {}
        self._states: dict[RequestKey, ResourceResult] = {}
        self._cache_by_key: dict[RequestKey, ResourceCache] = {}
        self._listeners: dict[RequestKey, dict[str, Callable[[ResourceResult], None]]] = {}
        self._failure_listeners: dict[str, Callable[[ResourceResult], None]] = {}
        self._projections: dict[RequestKey, _ProjectionRecord] = {}
        self._last_generation: dict[RequestKey, int] = {}
        self._metrics = {
            "submitted": 0,
            "deduplicated": 0,
            "completed": 0,
            "errors": 0,
            "retries": 0,
            "cancelled": 0,
            "cancelled_caller": 0,
            "cancelled_consumer_detached": 0,
            "cancelled_superseded": 0,
            "cancelled_invalidated": 0,
            "cancelled_shutdown": 0,
            "cancelled_policy": 0,
            "offline": 0,
            "invalidated": 0,
            "cache_hits": 0,
            "cache_stale": 0,
            "cache_misses": 0,
            "cache_memory_hits": 0,
            "cache_disk_hits": 0,
            "duration_seconds_total": 0.0,
            "duration_seconds_max": 0.0,
            "queue_wait_seconds_total": 0.0,
            "queue_wait_seconds_max": 0.0,
            "foreground_queue_wait_seconds_total": 0.0,
            "foreground_queue_wait_seconds_max": 0.0,
            "background_queue_wait_seconds_total": 0.0,
            "background_queue_wait_seconds_max": 0.0,
            "active_peak": 0,
            "workers_peak": 0,
            "workers_configured": self.max_workers,
            "background_workers_limit": self._background_workers_limit,
        }
        for service_name, limit in self._service_limits.items():
            self._metrics[f"service_limit_{service_name}"] = limit
        self._sequence = 0
        self._workers_active = 0
        self._closed = False
        self._workers = [
            threading.Thread(
                target=self._worker_loop,
                name=f"SafeLauncher-Request-{index + 1}",
                daemon=True,
            )
            for index in range(self.max_workers)
        ]
        for worker in self._workers:
            worker.start()

    def submit(self, spec: RequestSpec) -> RequestHandle:
        """Submit work, deduplicating an equal or older active generation."""
        loading_result: Any = None
        with self._condition:
            if self._closed:
                raise RuntimeError("RequestManager is shut down")

            current = self._active.get(spec.key)
            if current is not None:
                if spec.generation <= current.spec.generation:
                    self._metrics["deduplicated"] += 1
                    return self._handle_for(current)
                self._cancel_record_locked(current, "superseded")

            # Generation zero is the convenience API's implicit generation.
            # After invalidate(), the manager has advanced the tombstone so a
            # late result from the cancelled request cannot overwrite a new
            # request. Automatically advance the convenience request as well;
            # callers using explicit generations retain full ordering control.
            last_generation = self._last_generation.get(spec.key, -1)
            if current is None and spec.generation == 0 and last_generation >= 0:
                spec = replace(spec, generation=last_generation + 1)

            self._sequence += 1
            record = _RequestRecord(
                spec=spec,
                request_id=uuid.uuid4().hex,
                token=CancellationToken(spec.timeout_seconds, start_immediately=False),
                future=Future(),
                sequence=self._sequence,
                queued_at=time.monotonic(),
            )
            self._active[spec.key] = record
            self._metrics["submitted"] += 1
            self._metrics["active_peak"] = max(
                self._metrics["active_peak"], len(self._active)
            )
            self._last_generation[spec.key] = max(last_generation, spec.generation)
            loading_result = ResourceResult(
                key=spec.key,
                status=ResourceStatus.LOADING,
                request_id=record.request_id,
                generation=spec.generation,
            )
            self._states[spec.key] = loading_result
            target_queue = (
                self._background_queue
                if int(spec.priority) >= int(RequestPriority.BACKGROUND)
                else self._foreground_queue
            )
            target_queue.put((int(spec.priority), record.sequence, record))
            self._condition.notify_all()
            handle = self._handle_for(record)
        self._notify(spec.key, loading_result)
        return handle

    def request(
        self,
        key: RequestKey,
        loader,
        *,
        priority: RequestPriority = RequestPriority.NORMAL,
        retry_policy=None,
        generation: int = 0,
        metadata: dict | None = None,
        timeout_seconds: float | None = None,
    ) -> RequestHandle:
        """Convenience wrapper for constructing a :class:`RequestSpec`."""
        return self.submit(RequestSpec(
            key=key,
            loader=loader,
            priority=priority,
            retry_policy=retry_policy or RetryPolicy(),
            generation=generation,
            metadata=metadata or {},
            timeout_seconds=timeout_seconds,
        ))

    def request_cached(
        self,
        key: RequestKey,
        loader,
        *,
        max_age_seconds: float,
        cache: ResourceCache | None = None,
        cache_validator: Callable[[object], bool] | None = None,
        cache_encoder: Callable[[object], object] | None = None,
        cache_decoder: Callable[[object], object] | None = None,
        priority: RequestPriority = RequestPriority.NORMAL,
        retry_policy=None,
        generation: int = 0,
        metadata: dict | None = None,
        timeout_seconds: float | None = None,
        stale_while_revalidate: bool = True,
        content_type: str = "application/json",
        force_network: bool = False,
    ) -> RequestHandle:
        """Request one resource through the manager's shared cache.

        A cache can be supplied for an isolated feature or omitted when the
        manager was constructed with its application-scoped cache.
        """
        target_cache = cache or self.cache
        if target_cache is None:
            raise ValueError("request_cached requires a ResourceCache")
        spec = RequestSpec(
            key=key,
            loader=loader,
            priority=priority,
            retry_policy=retry_policy or RetryPolicy(),
            generation=generation,
            metadata=metadata or {},
            timeout_seconds=timeout_seconds,
        )
        return self.cached_request(
            spec,
            target_cache,
            max_age_seconds=max_age_seconds,
            cache_validator=cache_validator,
            cache_encoder=cache_encoder,
            cache_decoder=cache_decoder,
            stale_while_revalidate=stale_while_revalidate,
            content_type=content_type,
            force_network=force_network,
        )

    def request_many(
        self,
        specs_or_keys: Iterable[RequestSpec | RequestKey],
        loader=None,
        *,
        priority: RequestPriority = RequestPriority.NORMAL,
        retry_policy=None,
        generation: int = 0,
        timeout_seconds: float | None = None,
        progress=None,
        on_complete: Callable[[list[ResourceResult]], None] | None = None,
    ) -> list[RequestHandle]:
        """Submit a batch while retaining per-resource deduplication.

        ``progress`` receives ``(completed, total, result)`` as each request
        finishes. It is deliberately a plain callback so Qt and non-Qt
        consumers can choose their own thread-affinity bridge.
        """
        specs_or_keys = list(specs_or_keys)
        if loader is None:
            specs = specs_or_keys
        else:
            policy = retry_policy or RetryPolicy()
            specs = [
                RequestSpec(
                    key,
                    lambda token, key=key: loader(key, token),
                    priority=priority,
                    retry_policy=policy,
                    generation=generation,
                    timeout_seconds=timeout_seconds,
                )
                for key in specs_or_keys
            ]
        handles = [self.submit(spec) for spec in specs]
        self._attach_batch_callbacks(handles, progress, on_complete)
        return handles

    def request_many_cached(
        self,
        specs_or_keys: Iterable[RequestSpec | RequestKey],
        loader=None,
        *,
        max_age_seconds: float,
        cache: ResourceCache | None = None,
        cache_validator: Callable[[object], bool] | None = None,
        cache_encoder: Callable[[object], object] | None = None,
        cache_decoder: Callable[[object], object] | None = None,
        priority: RequestPriority = RequestPriority.NORMAL,
        retry_policy=None,
        generation: int = 0,
        timeout_seconds: float | None = None,
        stale_while_revalidate: bool = True,
        content_type: str = "application/json",
        force_network: bool = False,
        progress=None,
        on_complete: Callable[[list[ResourceResult]], None] | None = None,
    ) -> list[RequestHandle]:
        """Submit a batch through the cache while preserving per-key dedupe."""
        target_cache = cache or self.cache
        if target_cache is None:
            raise ValueError("request_many_cached requires a ResourceCache")
        values = list(specs_or_keys)
        if loader is None:
            specs = values
        else:
            policy = retry_policy or RetryPolicy()
            specs = [
                RequestSpec(
                    key,
                    lambda token, key=key: loader(key, token),
                    priority=priority,
                    retry_policy=policy,
                    generation=generation,
                    timeout_seconds=timeout_seconds,
                )
                for key in values
            ]
        handles = [
            self.cached_request(
                spec,
                target_cache,
                max_age_seconds=max_age_seconds,
                cache_validator=cache_validator,
                cache_encoder=cache_encoder,
                cache_decoder=cache_decoder,
                stale_while_revalidate=stale_while_revalidate,
                content_type=content_type,
                force_network=force_network,
            )
            for spec in specs
        ]
        self._attach_batch_callbacks(handles, progress, on_complete)
        return handles

    def project(
        self,
        source: RequestHandle,
        key: RequestKey,
        mapper: Callable[[object], object],
        *,
        generation: int | None = None,
    ) -> RequestHandle:
        """Expose a derived resource without starting another transport.

        A projection follows the source request's lifecycle and maps its
        values into a separate manager key for existing UI bindings.  It has
        no independent persistent cache: the source remains the sole cache
        authority.  Cancelling a projection detaches that consumer only and
        deliberately leaves the shared source request alive for other users.
        """
        if not isinstance(key, RequestKey):
            raise TypeError("project requires a RequestKey")
        if not callable(mapper):
            raise TypeError("project requires a callable mapper")
        target_generation = max(
            int(source.generation),
            int(source.generation if generation is None else generation),
        )
        projection_id = "projection-" + uuid.uuid4().hex
        future: Future[Any] = Future()
        record = _ProjectionRecord(
            key=key,
            source=source,
            request_id=projection_id,
            generation=target_generation,
            future=future,
            mapper=mapper,
        )

        previous = None
        previous_cancelled: Any = None
        with self._condition:
            target_generation = max(
                target_generation,
                self._last_generation.get(key, -1),
            )
            record.generation = target_generation
            previous = self._projections.get(key)
            if (
                previous is not None
                and previous.active
                and previous.source.request_id == source.request_id
                and target_generation <= previous.generation
            ):
                self._metrics["deduplicated"] += 1
                return RequestHandle(
                    key,
                    previous.request_id,
                    previous.generation,
                    previous.future,
                    lambda previous=previous: self._cancel_projection(previous),
                )
            if previous is not None:
                target_generation = max(target_generation, previous.generation + 1)
                record.generation = target_generation
                previous.active = False
                previous_cancelled = ResourceResult(
                    key=previous.key,
                    status=ResourceStatus.CANCELLED,
                    error=RequestCancelled("Projection was superseded"),
                    request_id=previous.request_id,
                    generation=previous.generation,
                )
            self._projections[key] = record
            self._last_generation[key] = max(
                self._last_generation.get(key, -1), target_generation
            )

        if previous is not None and previous.unsubscribe is not None:
            previous.unsubscribe()
        if previous is not None and previous_cancelled is not None:
            if not previous.future.done():
                previous.future.set_result(previous_cancelled)
            self._notify(key, previous_cancelled)

        def map_result(result: ResourceResult) -> ResourceResult:
            value = None
            error = result.error
            status = result.status
            if result.value is not None and status in {
                ResourceStatus.READY,
                ResourceStatus.STALE,
            }:
                try:
                    value = mapper(result.value)
                except Exception as exc:
                    status = ResourceStatus.ERROR
                    error = exc
            return ResourceResult(
                key=key,
                status=status,
                value=value,
                error=error,
                request_id=projection_id,
                generation=target_generation,
                from_cache=result.from_cache,
                cache_source=result.cache_source,
                updated_at=result.updated_at,
            )

        def on_source_state(result: ResourceResult) -> None:
            with self._condition:
                if not record.active or self._projections.get(key) is not record:
                    return
            self._notify(key, map_result(result))

        unsubscribe = self.subscribe(source.key, on_source_state, emit_current=True)
        with self._condition:
            if not record.active or self._projections.get(key) is not record:
                unsubscribe()
            else:
                record.unsubscribe = unsubscribe

        def on_source_done(source_future: Future) -> None:
            try:
                source_future.result()
            except Exception as exc:
                source_result: ResourceResult[Any] = ResourceResult(
                    key=source.key,
                    status=ResourceStatus.ERROR,
                    error=exc,
                    request_id=source.request_id,
                    generation=source.generation,
                )
            else:
                # cached_request() can complete its Future before emitting a
                # stale fallback notification.  Prefer the manager's latest
                # state when it is available so subscribers and the returned
                # projection agree on the usable value.
                source_result = self.state(source.key)
                if source_result.status == ResourceStatus.IDLE:
                    source_result = source_future.result()
            projected = map_result(source_result)
            with self._condition:
                if not record.active or self._projections.get(key) is not record:
                    return
                record.active = False
                self._projections.pop(key, None)
            if not future.done():
                future.set_result(projected)
            if record.unsubscribe is not None:
                record.unsubscribe()
            self._notify(key, projected)

        source.future.add_done_callback(on_source_done)
        return RequestHandle(
            key,
            projection_id,
            target_generation,
            future,
            lambda record=record: self._cancel_projection(record),
        )

    def _cancel_projection(
        self,
        record: _ProjectionRecord,
        *,
        require_unsubscribed: bool = False,
    ) -> bool:
        with self._condition:
            if require_unsubscribed and self._listeners.get(record.key):
                return False
            if not record.active or self._projections.get(record.key) is not record:
                return False
            record.active = False
            self._projections.pop(record.key, None)
            result: ResourceResult[Any] = ResourceResult(
                key=record.key,
                status=ResourceStatus.CANCELLED,
                error=RequestCancelled("Projection was cancelled"),
                request_id=record.request_id,
                generation=record.generation,
            )
        if not record.future.done():
            record.future.set_result(result)
        if record.unsubscribe is not None:
            record.unsubscribe()
        self._notify(record.key, result)
        return True

    @staticmethod
    def _attach_batch_callbacks(
        handles: list[RequestHandle],
        progress,
        on_complete: Callable[[list[ResourceResult]], None] | None,
    ) -> None:
        """Attach one consistent progress/completion contract to a batch."""
        if progress is None and on_complete is None:
            return
        total = len(handles)
        if total == 0:
            if on_complete is not None:
                try:
                    on_complete([])
                except Exception:
                    logger.exception("Empty batch completion callback failed")
            return

        completed = 0
        results: list[ResourceResult | None] = [None] * total
        progress_lock = threading.Lock()

        def on_done(index: int, future: Future) -> None:
            nonlocal completed
            try:
                result = future.result()
            except Exception as exc:
                result = ResourceResult(
                    key=handles[index].key,
                    status=ResourceStatus.ERROR,
                    error=exc,
                    request_id=handles[index].request_id,
                    generation=handles[index].generation,
                )
            with progress_lock:
                results[index] = result
                completed += 1
                current = completed
                finished = completed == total
                completed_results = list(results) if finished else None
            if progress is not None:
                try:
                    progress(current, total, result)
                except Exception:
                    logger.exception("Batch progress callback failed")
            if finished and on_complete is not None:
                try:
                    on_complete(completed_results or [])
                except Exception:
                    logger.exception("Batch completion callback failed")

        for index, handle in enumerate(handles):
            handle.future.add_done_callback(
                lambda future, index=index: on_done(index, future)
            )

    def invalidate(self, key: RequestKey) -> bool:
        """Cancel current work and discard the current resource state."""
        projections = []
        with self._condition:
            direct_projection = self._projections.pop(key, None)
            if direct_projection is not None:
                direct_projection.active = False
                projections.append(direct_projection)
            for projection_key, projection in tuple(self._projections.items()):
                if projection.source.key == key:
                    self._projections.pop(projection_key, None)
                    projection.active = False
                    projections.append(projection)
            record = self._active.get(key)
            existed = record is not None or key in self._states or bool(projections)
            if existed:
                self._metrics["invalidated"] += 1
            cache = self._cache_by_key.pop(key, None)
            if record is not None:
                self._cancel_record_locked(record, "invalidated")
                # Remove the cancelled record immediately. Its worker may
                # still be unwinding, but the next request must be allowed to
                # start and its older completion will be suppressed by the
                # generation tombstone below.
                self._active.pop(key, None)
            generation = self._last_generation.get(key, -1) + 1
            self._last_generation[key] = generation
            idle: ResourceResult[Any] = ResourceResult(
                key=key,
                status=ResourceStatus.IDLE,
                request_id="invalidate-" + uuid.uuid4().hex,
                generation=generation,
            )
            self._states[key] = idle
        for projection in projections:
            if projection.unsubscribe is not None:
                projection.unsubscribe()
            projection_result: ResourceResult[Any] = ResourceResult(
                key=projection.key,
                status=ResourceStatus.CANCELLED,
                error=RequestCancelled("Projection was invalidated"),
                request_id=projection.request_id,
                generation=projection.generation,
            )
            if not projection.future.done():
                projection.future.set_result(projection_result)
            self._notify(projection.key, projection_result)
        if cache is not None:
            cache.invalidate(key)
        elif self.cache is not None:
            self.cache.invalidate(key)
        self._notify(key, idle)
        return existed

    def state(self, key: RequestKey) -> ResourceResult:
        """Return the latest known state, or an explicit idle result."""
        with self._condition:
            return self._states.get(key, ResourceResult(key=key, status=ResourceStatus.IDLE))

    def metrics(self) -> dict[str, int | float]:
        """Return a point-in-time copy of request activity counters."""
        with self._condition:
            snapshot = dict(self._metrics)
            snapshot["active_current"] = len(self._active)
            snapshot["workers_current"] = self._workers_active
            for service_name, limit in self._service_limits.items():
                snapshot[f"service_active_{service_name}"] = self._service_active.get(service_name, 0)
                snapshot[f"service_limit_{service_name}"] = limit
        cache_lookups = (
            snapshot.get("cache_hits", 0)
            + snapshot.get("cache_stale", 0)
            + snapshot.get("cache_misses", 0)
        )
        snapshot["cache_hit_rate"] = (
            (snapshot.get("cache_hits", 0) + snapshot.get("cache_stale", 0))
            / cache_lookups
            if cache_lookups
            else 0.0
        )
        return snapshot

    def pending_work_count(self) -> int:
        """Queued/running work, including invalidated loaders still unwinding.

        Active resource keys alone are not a safe shutdown barrier: invalidation
        can remove a key while its old loader still owns a transport or file.
        """
        with self._foreground_queue.mutex:
            foreground_pending = self._foreground_queue.unfinished_tasks
        with self._background_queue.mutex:
            background_pending = self._background_queue.unfinished_tasks
        return foreground_pending + background_pending

    def cached_request(
        self,
        spec: RequestSpec,
        cache: ResourceCache,
        *,
        max_age_seconds: float,
        cache_validator: Callable[[object], bool] | None = None,
        cache_encoder: Callable[[object], object] | None = None,
        cache_decoder: Callable[[object], object] | None = None,
        stale_while_revalidate: bool = True,
        content_type: str = "application/json",
        force_network: bool = False,
    ) -> RequestHandle:
        """Serve cache data or force a new transport request.

        ``force_network`` is for explicit recovery/manual refresh actions. It
        invalidates the resource before submitting work, so an active request
        and a fresh cache entry cannot silently satisfy the refresh. Normal
        callers retain the existing stale-while-revalidate behavior.
        """
        with self._condition:
            self._cache_by_key[spec.key] = cache
        if force_network:
            self.invalidate(spec.key)
            # ``invalidate`` advances the manager tombstone so a late result
            # from the superseded request cannot win. The replacement must be
            # submitted at that same-or-newer generation, otherwise its own
            # completion would be discarded as stale.
            invalidated_generation = self.state(spec.key).generation
            if invalidated_generation > spec.generation:
                spec = replace(spec, generation=invalidated_generation)
            with self._condition:
                self._cache_by_key[spec.key] = cache
        cached = cache.get(spec.key)
        if cached is not None and cache_decoder is not None:
            try:
                decoded_value = cache_decoder(cached.value)
            except Exception:
                decoded_value = None
                cache.invalidate(spec.key)
                cached = None
            else:
                cached = CacheEntry(
                    cached.key,
                    decoded_value,
                    cached.stored_at,
                    cached.content_type,
                    cached.source,
                )
        if cached is not None and cache_validator is not None:
            try:
                valid = bool(cache_validator(cached.value))
            except Exception:
                valid = False
            if not valid:
                cache.invalidate(spec.key)
                cached = None
        with self._condition:
            last_gen = self._last_generation.get(spec.key, -1)
            if spec.generation == 0 and last_gen > 0:
                spec = RequestSpec(
                    key=spec.key,
                    loader=spec.loader,
                    priority=spec.priority,
                    retry_policy=spec.retry_policy,
                    generation=last_gen,
                    metadata=dict(spec.metadata),
                    timeout_seconds=spec.timeout_seconds,
                )

        if cached is not None and cached.is_fresh(max_age_seconds):
            self._increment_metric("cache_hits")
            self._increment_metric(
                "cache_memory_hits" if cached.source == "memory" else "cache_disk_hits"
            )
            result = ResourceResult(
                key=spec.key,
                status=ResourceStatus.READY,
                value=cached.value,
                request_id="cache-" + uuid.uuid4().hex,
                generation=spec.generation,
                from_cache=True,
                cache_source=cached.source,
                updated_at=cached.stored_at,
            )
            future: Future[Any] = Future()
            future.set_result(result)
            self._notify(spec.key, result)
            return RequestHandle(spec.key, result.request_id, spec.generation, future, lambda: False)

        if cached is not None and stale_while_revalidate:
            self._increment_metric("cache_stale")
            self._increment_metric(
                "cache_memory_hits" if cached.source == "memory" else "cache_disk_hits"
            )
            self._notify(spec.key, ResourceResult(
                key=spec.key,
                status=ResourceStatus.STALE,
                value=cached.value,
                request_id="cache-" + uuid.uuid4().hex,
                generation=spec.generation,
                from_cache=True,
                cache_source=cached.source,
                updated_at=cached.stored_at,
            ))

        if cached is None:
            self._increment_metric("cache_misses")

        if cached is not None:
            metadata = dict(spec.metadata)
            metadata["__stale_cache_entry"] = cached
            spec = RequestSpec(
                key=spec.key,
                loader=spec.loader,
                priority=spec.priority,
                retry_policy=spec.retry_policy,
                generation=spec.generation,
                metadata=metadata,
                timeout_seconds=spec.timeout_seconds,
            )

        try:
            offline = self._offline_check() and not spec.metadata.get("allow_offline", False)
        except Exception:
            offline = False
        if offline:
            self._increment_metric("offline")
            offline_result: ResourceResult[Any] = ResourceResult(
                key=spec.key,
                status=ResourceStatus.OFFLINE,
                request_id="offline-" + uuid.uuid4().hex,
                generation=spec.generation,
            )
            future = Future()
            future.set_result(offline_result)
            self._notify(spec.key, offline_result)
            if cached is not None:
                self._notify(spec.key, ResourceResult(
                    key=spec.key,
                    status=ResourceStatus.STALE,
                    value=cached.value,
                    error=offline_result.error,
                    request_id=offline_result.request_id,
                    generation=spec.generation,
                    from_cache=True,
                    cache_source=cached.source,
                    updated_at=cached.stored_at,
                ))
            return RequestHandle(
                spec.key,
                offline_result.request_id,
                spec.generation,
                future,
                lambda: False,
            )

        # Persist inside the managed loader, before RequestManager removes the
        # active record. Attaching a Future callback here is racy for very fast
        # loaders: the worker can finish before this method gets a chance to
        # register that callback, allowing a second caller to start duplicate
        # transport work before the cache is populated.
        original_loader = spec.loader

        def load_and_cache(token: CancellationToken):
            value = original_loader(token)
            token.raise_if_cancelled()
            try:
                if cache_validator is not None and not cache_validator(value):
                    return value
                encoded = cache_encoder(value) if cache_encoder is not None else value
                cache.put(
                    spec.key,
                    encoded,
                    content_type=content_type,
                    stored_at=time.time(),
                )
            except Exception:
                # Cache persistence remains best effort; the network result is
                # still a valid successful resource when disk writes fail.
                logger.debug("Ignoring non-fatal error in best-effort step", exc_info=True)
            return value

        spec = RequestSpec(
            key=spec.key,
            loader=load_and_cache,
            priority=spec.priority,
            retry_policy=spec.retry_policy,
            generation=spec.generation,
            metadata=spec.metadata,
            timeout_seconds=spec.timeout_seconds,
        )
        return self.submit(spec)

    def subscribe(
        self,
        key: RequestKey,
        callback: Callable[[ResourceResult], None],
        *,
        emit_current: bool = True,
    ) -> Callable[[], None]:
        """Subscribe to state changes and return an unsubscribe function."""
        token = uuid.uuid4().hex
        with self._condition:
            self._listeners.setdefault(key, {})[token] = callback
            current = self._states.get(key)
        if emit_current and current is not None:
            try:
                callback(current)
            except Exception:
                logger.exception("Initial request state callback failed for %s", key)

        def unsubscribe() -> None:
            with self._condition:
                listeners = self._listeners.get(key)
                if listeners:
                    listeners.pop(token, None)
                    if not listeners:
                        self._listeners.pop(key, None)

        return unsubscribe

    def subscribe_failures(
        self,
        callback: Callable[[ResourceResult], None],
    ) -> Callable[[], None]:
        """Observe transient remote failures across resources and unsubscribe later."""
        token = uuid.uuid4().hex
        with self._condition:
            self._failure_listeners[token] = callback

        def unsubscribe() -> None:
            with self._condition:
                self._failure_listeners.pop(token, None)

        return unsubscribe

    def cancel(self, key: RequestKey, generation: int | None = None, *, reason: str = "caller") -> bool:
        projection = None
        with self._condition:
            record = self._active.get(key)
            if record is not None:
                if generation is not None and record.spec.generation != generation:
                    return False
                self._cancel_record_locked(record, reason)
                return True
            projection = self._projections.get(key)
            if projection is None or (
                generation is not None and projection.generation != generation
            ):
                return False
        return self._cancel_projection(projection)

    def cancel_if_unsubscribed(
        self,
        key: RequestKey,
        *,
        request_id: str | None = None,
        generation: int | None = None,
        reason: str = "consumer_detached",
    ) -> bool:
        """Cancel work only when no listeners still need the request.

        A request may be deduplicated across several UI consumers.  A binding
        closing must therefore not cancel work owned by another binding.
        """
        projection = None
        with self._condition:
            if self._listeners.get(key):
                return False
            record = self._active.get(key)
            if record is not None:
                if request_id is not None and record.request_id != request_id:
                    return False
                if generation is not None and record.spec.generation != generation:
                    return False
                self._cancel_record_locked(record, reason)
                return True
            projection = self._projections.get(key)
            if projection is None:
                return False
            if request_id is not None and projection.request_id != request_id:
                return False
            if generation is not None and projection.generation != generation:
                return False
        return self._cancel_projection(projection, require_unsubscribed=True)

    def cancel_matching(
        self, predicate: Callable[[RequestSpec], bool], *, reason: str = "caller"
    ) -> int:
        """Cooperatively cancel active requests whose specs match ``predicate``."""
        if not callable(predicate):
            raise TypeError("predicate must be callable")
        cancelled = 0
        with self._condition:
            for record in tuple(self._active.values()):
                try:
                    matches = bool(predicate(record.spec))
                except Exception:
                    logger.exception("Request cancellation predicate failed")
                    continue
                if matches and not record.token.cancelled:
                    self._cancel_record_locked(record, reason)
                    cancelled += 1
            if cancelled:
                self._condition.notify_all()
        return cancelled

    def shutdown(self, wait: bool = True) -> None:
        """Stop accepting work and cooperatively stop all queued/running work."""
        with self._condition:
            if self._closed:
                return
            self._closed = True
            for record in self._active.values():
                self._cancel_record_locked(record, "shutdown")
            self._condition.notify_all()
        if wait:
            for worker in self._workers:
                worker.join()

    def _handle_for(self, record: _RequestRecord) -> RequestHandle:
        return RequestHandle(
            key=record.spec.key,
            request_id=record.request_id,
            generation=record.spec.generation,
            future=record.future,
            _cancel=lambda record=record: self._cancel_record(record),
            _cancel_with_reason=lambda reason, record=record: self._cancel_record(record, reason),
        )

    def _cancel_record(self, record: _RequestRecord, reason: str = "caller") -> bool:
        with self._condition:
            current = self._active.get(record.spec.key)
            if current is not record:
                return False
            self._cancel_record_locked(record, reason)
            return True

    @staticmethod
    def _normalize_cancel_reason(reason: str) -> str:
        allowed = {"caller", "consumer_detached", "superseded", "invalidated", "shutdown", "policy"}
        value = str(reason or "caller").strip().lower()
        return value if value in allowed else "caller"

    def _cancel_record_locked(self, record: _RequestRecord, reason: str) -> None:
        record.cancellation_reason = self._normalize_cancel_reason(reason)
        record.token.cancel()

    def _service_for(self, record: _RequestRecord) -> str:
        declared = str(record.spec.metadata.get("service", "") or "").strip().lower()
        if declared in self._service_limits:
            return declared
        resource = record.spec.key.resource.lower()
        if resource.startswith("artwork-"):
            return "artwork"
        if resource.startswith("steam-"):
            return "steam"
        if resource.startswith("cloud-"):
            return "cloud"
        if resource.startswith("profile-"):
            return "profile"
        if resource.startswith("achievement-"):
            return "achievements"
        return ""

    def _take_eligible(self, work_queue):
        """Take the highest-priority request whose service has free capacity."""
        with work_queue.mutex:
            eligible = []
            for index, (_priority, _sequence, record) in enumerate(work_queue.queue):
                service = self._service_for(record)
                limit = self._service_limits.get(service, self.max_workers)
                if not service or self._service_active.get(service, 0) < limit:
                    eligible.append((work_queue.queue[index], index))
            if not eligible:
                return None
            _item, selected_index = min(eligible, key=lambda pair: pair[0][:2])
            item = work_queue.queue[selected_index]
            tail = work_queue.queue.pop()
            if selected_index < len(work_queue.queue):
                work_queue.queue[selected_index] = tail
                heapq.heapify(work_queue.queue)
            work_queue.not_full.notify()
            return item[2]

    def _worker_loop(self) -> None:
        while True:
            record = None
            lane = "foreground"
            with self._condition:
                while record is None:
                    record = self._take_eligible(self._foreground_queue)
                    if record is not None:
                        lane = "foreground"
                    else:
                        if (
                            self._background_workers_active < self._background_workers_limit
                            or self._closed
                        ):
                            record = self._take_eligible(self._background_queue)
                            if record is not None:
                                lane = "background"
                                self._background_workers_active += 1
                    if record is not None:
                        service = self._service_for(record)
                        if service:
                            self._service_active[service] = self._service_active.get(service, 0) + 1
                        break
                    if self._closed:
                        return
                    self._condition.wait()
            try:
                with self._condition:
                    self._workers_active += 1
                    self._metrics["workers_peak"] = max(
                        self._metrics["workers_peak"], self._workers_active
                    )
                self._run_record(record)
            finally:
                with self._condition:
                    self._workers_active = max(0, self._workers_active - 1)
                    if lane == "background":
                        self._background_workers_active = max(0, self._background_workers_active - 1)
                    service = self._service_for(record)
                    if service:
                        self._service_active[service] = max(
                            0, self._service_active.get(service, 0) - 1
                        )
                    self._condition.notify_all()
                (self._background_queue if lane == "background" else self._foreground_queue).task_done()

    def _run_record(self, record: _RequestRecord) -> None:
        record.started_at = time.monotonic()
        queue_wait = max(0.0, record.started_at - record.queued_at)
        with self._condition:
            self._metrics["queue_wait_seconds_total"] += queue_wait
            self._metrics["queue_wait_seconds_max"] = max(
                self._metrics["queue_wait_seconds_max"], queue_wait
            )
            lane = "background" if int(record.spec.priority) >= int(RequestPriority.BACKGROUND) else "foreground"
            total_key = f"{lane}_queue_wait_seconds_total"
            max_key = f"{lane}_queue_wait_seconds_max"
            self._metrics[total_key] += queue_wait
            self._metrics[max_key] = max(self._metrics[max_key], queue_wait)
        if queue_wait >= 1.0:
            tag = str(record.spec.metadata.get("tag", "") or "")
            logger.debug(
                "Request %s%s waited %.2fs before execution",
                record.spec.key,
                f" ({tag})" if tag else "",
                queue_wait,
            )
        record.token.start()
        if record.token.cancelled:
            self._finish(record, self._cancelled_result(record))
            return
        try:
            if self._offline_check() and not record.spec.metadata.get("allow_offline", False):
                self._increment_metric("offline")
                self._finish(record, ResourceResult(
                    key=record.spec.key,
                    status=ResourceStatus.OFFLINE,
                    request_id=record.request_id,
                    generation=record.spec.generation,
                ))
                return
        except Exception as exc:
            logger.debug("Offline check failed: %s", exc)

        policy = record.spec.retry_policy
        for attempt in range(policy.max_attempts):
            try:
                record.token.raise_if_cancelled()
                value = record.spec.loader(record.token)
                record.token.raise_if_cancelled()
                self._finish(record, ResourceResult(
                    key=record.spec.key,
                    status=ResourceStatus.READY,
                    value=value,
                    request_id=record.request_id,
                    generation=record.spec.generation,
                    updated_at=time.time(),
                ))
                return
            except RequestCancelled as exc:
                self._finish(record, self._cancelled_result(record, exc))
                return
            except Exception as exc:
                if record.token.cancelled:
                    self._finish(record, self._cancelled_result(record, exc))
                    return
                if record.token.timed_out:
                    self._finish(record, ResourceResult(
                        key=record.spec.key,
                        status=resource_status_for_error(exc),
                        error=exc,
                        request_id=record.request_id,
                        generation=record.spec.generation,
                    ))
                    return
                try:
                    retryable = policy.should_retry(exc)
                except Exception:
                    # A custom classifier belongs to the caller, but a bug in
                    # that hook must not strand the request future forever.
                    logger.exception("Retry classifier failed for %s", record.spec.key)
                    retryable = False
                if attempt + 1 >= policy.max_attempts or not retryable:
                    self._finish(record, ResourceResult(
                        key=record.spec.key,
                        status=resource_status_for_error(exc),
                        error=exc,
                        request_id=record.request_id,
                        generation=record.spec.generation,
                    ))
                    return
                self._increment_metric("retries")
                delay = min(policy.max_delay_seconds, policy.base_delay_seconds * (2 ** attempt))
                if policy.jitter_ratio:
                    delay *= 1 + ((self._random_value() * 2 - 1) * policy.jitter_ratio)
                if delay > 0:
                    if self._interruptible_sleep:
                        cancelled = record.token.wait(delay)
                    else:
                        self._sleep(max(0.0, delay))
                        cancelled = record.token.cancelled
                    if cancelled or record.token.timed_out:
                        if record.token.timed_out and not record.token.cancelled:
                            self._finish(record, ResourceResult(
                                key=record.spec.key,
                                status=resource_status_for_error(RequestTimeout("Request exceeded its timeout during retry backoff")),
                                error=RequestTimeout("Request exceeded its timeout during retry backoff"),
                                request_id=record.request_id,
                                generation=record.spec.generation,
                            ))
                            return
                        self._finish(record, self._cancelled_result(record, RequestCancelled("Request was cancelled during retry backoff")))
                        return

    @staticmethod
    def _cancelled_result(record: _RequestRecord, error: BaseException | None = None) -> ResourceResult:
        return ResourceResult(
            key=record.spec.key,
            status=ResourceStatus.CANCELLED,
            error=error or RequestCancelled("Request was cancelled"),
            request_id=record.request_id,
            generation=record.spec.generation,
        )

    def _finish(self, record: _RequestRecord, result: ResourceResult) -> None:
        duration = max(0.0, time.monotonic() - record.started_at) if record.started_at else 0.0
        with self._condition:
            self._metrics["duration_seconds_total"] += duration
            self._metrics["duration_seconds_max"] = max(
                self._metrics["duration_seconds_max"], duration
            )
        self._increment_metric("completed")
        if result.status == ResourceStatus.ERROR:
            self._increment_metric("errors")
        elif result.status == ResourceStatus.CANCELLED:
            self._increment_metric("cancelled")
            self._increment_metric(
                f"cancelled_{self._normalize_cancel_reason(record.cancellation_reason)}"
            )
        with self._condition:
            current = self._active.get(record.spec.key)
            last_generation = self._last_generation.get(record.spec.key, -1)
            is_current_generation = result.generation >= last_generation
            listener_result = result
            stale_entry = record.spec.metadata.get("__stale_cache_entry")
            if is_current_generation:
                if stale_entry is not None and result.status in {
                    ResourceStatus.ERROR,
                    ResourceStatus.OFFLINE,
                    ResourceStatus.UNAVAILABLE,
                    ResourceStatus.AUTHENTICATION_REQUIRED,
                    ResourceStatus.PERMISSION_DENIED,
                    ResourceStatus.CONFLICT,
                }:
                    listener_result = ResourceResult(
                        key=record.spec.key,
                        status=ResourceStatus.STALE,
                        value=stale_entry.value,
                        error=result.error,
                        request_id=result.request_id,
                        generation=result.generation,
                        from_cache=True,
                        cache_source=stale_entry.source,
                        updated_at=stale_entry.stored_at,
                    )
                    self._states[record.spec.key] = listener_result
                else:
                    self._states[record.spec.key] = result
            listeners = list(self._listeners.get(record.spec.key, {}).values()) if is_current_generation else []
            failure_listeners = list(self._failure_listeners.values())
            current = self._active.get(record.spec.key)
            if current is record:
                self._active.pop(record.spec.key, None)
        if not record.future.done():
            record.future.set_result(result)
        for callback in listeners:
            try:
                callback(listener_result)
            except Exception:
                logger.exception("Request listener failed for %s", result.key)
        if result.error_category in {"timeout", "transient", "unavailable"}:
            for callback in failure_listeners:
                try:
                    callback(result)
                except Exception:
                    logger.exception("Request failure listener failed for %s", result.key)

    def _increment_metric(self, name: str) -> None:
        with self._condition:
            self._metrics[name] = self._metrics.get(name, 0) + 1

    def _notify(self, key: RequestKey, result: ResourceResult) -> None:
        with self._condition:
            last_generation = self._last_generation.get(key, -1)
            if result.generation < last_generation:
                return
            self._last_generation[key] = result.generation
            self._states[key] = result
            listeners = list(self._listeners.get(key, {}).values())
        for callback in listeners:
            try:
                callback(result)
            except Exception:
                logger.exception("Request listener failed for %s", result.key)


ResourceManager = RequestManager

__all__ = ["RequestHandle", "RequestManager", "ResourceManager"]
