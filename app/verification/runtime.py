"""Lease-fenced SQLite worker for verification runs."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import httpx
from openai import APIConnectionError, APIStatusError
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.core.errors import AppError, ForbiddenError
from app.db.base import ensure_utc, utcnow
from app.db.models.verification import ArtifactRevision, VerificationRun, VerificationStep
from app.verification.access import (
    authorize_outbound,
    effective_domains,
    live_policy,
    require_member,
    resolve_sources,
    selected_versions,
)
from app.verification.artifacts import persist_report, prepare_evidence
from app.verification.contracts import (
    EXECUTOR_VERSION,
    BudgetExceeded,
    ExecutionStopped,
    ExternalCallUnknown,
    NoReadableSourcesError,
    Outbound,
    ProviderUnavailable,
    VerificationNotFound,
    VerificationResult,
)
from app.verification.store import (
    account_runtime,
    append_event,
    begin_write,
    finish_run,
    json_digest,
    mark_interrupted_model_steps,
)

__all__ = [
    "BudgetExceeded",
    "ExecutionStopped",
    "ExternalCallUnknown",
    "ProviderUnavailable",
    "VerificationContext",
    "VerificationResult",
    "VerificationWorker",
]

logger = logging.getLogger(__name__)

MAX_STEP_ATTEMPTS = 2


class RetryableProviderError(Exception):
    """The previous model request is safe to attempt again."""


def _model_dispatch_failure(error: Exception) -> str | None:
    if isinstance(error, APIStatusError):
        if error.status_code == 408 or error.status_code >= 500:
            return "unknown"
        return "retry_response" if error.status_code == 429 else "rejected"
    transport = error.__cause__ if isinstance(error, APIConnectionError) else error
    if isinstance(
        transport,
        (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.ProxyError),
    ):
        return "retry_unsent"
    if isinstance(
        error, (APIConnectionError, httpx.TransportError, TimeoutError, ExternalCallUnknown)
    ):
        return "unknown"
    return None


def _step_key(key: str, outbound: Outbound | None, web_target: str | None) -> str:
    return json_digest({"key": key, "outbound": outbound, "web_target": web_target})


@dataclass
class VerificationContext:
    run_id: str
    partition_id: str
    user_id: str
    generation: int
    inputs: dict
    parent_report: dict | None
    session_factory: async_sessionmaker[AsyncSession]
    _step_locks: dict[str, asyncio.Lock] = field(default_factory=dict, init=False, repr=False)

    async def _lease(self, db: AsyncSession) -> VerificationRun:
        run = await db.get(VerificationRun, self.run_id)
        if (
            run is None
            or run.status != "running"
            or run.lease_generation != self.generation
            or run.lease_expires_at is None
            or ensure_utc(run.lease_expires_at) <= utcnow()
        ):
            raise ExecutionStopped()
        return run

    async def _authorize(
        self,
        db: AsyncSession,
        source_version_ids: Iterable[str],
        outbound: Outbound | None,
        web_target: str | None,
        web_origin: str | None = None,
    ) -> None:
        await require_member(db, self.partition_id, self.user_id, write=True)
        version_ids = set(selected_versions(self.inputs))
        version_ids.update(source_version_ids)
        if parent := self.inputs.get("parent_revision"):
            revision = await db.get(ArtifactRevision, (parent["artifact_id"], parent["revision"]))
            if revision is None:
                raise VerificationNotFound()
            version_ids.update(revision.source_version_ids)
        versions = await resolve_sources(db, self.partition_id, version_ids, user_id=self.user_id)
        if outbound:
            policy = await live_policy(db, self.partition_id)
            authorize_outbound(self.inputs, policy, versions, outbound, web_target, web_origin)

    async def authorize(
        self,
        source_version_ids: Iterable[str] = (),
        *,
        outbound: Outbound | None = None,
        web_target: str | None = None,
        web_origin: str | None = None,
    ) -> None:
        async with self.session_factory() as db:
            await self._lease(db)
            await self._authorize(db, source_version_ids, outbound, web_target, web_origin)

    async def effective_web_domains(self) -> list[str]:
        async with self.session_factory() as db:
            await self._lease(db)
            await self._authorize(db, (), None, None)
            policy = await live_policy(db, self.partition_id)
            return effective_domains(self.inputs, policy)

    async def charge_web_redirect(self, target: str, origin: str) -> None:
        """Reserve an additional web request before following a redirect."""
        async with self.session_factory() as db:
            await begin_write(db)
            run = await self._lease(db)
            await self._authorize(db, (), "web_open", target, origin)
            _reserve(run, {"web_open": 1})
            await db.commit()

    async def progress(self, stage: str, completed: int = 0, total: int | None = None) -> None:
        snapshot = {"stage": stage, "completed": completed, "total": total}
        async with self.session_factory() as db:
            await begin_write(db)
            run = await self._lease(db)
            if run.progress != snapshot:
                run.progress = snapshot
                append_event(db, run, "progress", progress=snapshot)
            await db.commit()

    async def step(
        self,
        key: str,
        operation: Callable[[], Awaitable[Any]],
        *,
        outbound: Outbound | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        source_version_ids: Iterable[str] = (),
        web_target: str | None = None,
    ) -> Any:
        """Run a stable checkpoint and reserve each outbound dispatch before invoking it."""
        step_key = _step_key(key, outbound, web_target)
        lock = self._step_locks.setdefault(step_key, asyncio.Lock())
        versions = tuple(source_version_ids)
        async with lock:
            last_failure = None
            for _ in range(MAX_STEP_ATTEMPTS):
                try:
                    return await self._run_step(
                        step_key,
                        operation,
                        outbound,
                        input_tokens,
                        output_tokens,
                        versions,
                        web_target,
                    )
                except RetryableProviderError as exc:
                    last_failure = exc
            raise ProviderUnavailable() from last_failure

    async def _run_step(
        self,
        step_key: str,
        operation: Callable[[], Awaitable[Any]],
        outbound: Outbound | None,
        input_tokens: int,
        output_tokens: int,
        source_version_ids: tuple[str, ...],
        web_target: str | None,
    ) -> Any:
        identity = (self.run_id, step_key)
        async with self.session_factory() as db:
            await begin_write(db)
            run = await self._lease(db)
            await self._authorize(db, source_version_ids, outbound, web_target)
            step = await db.get(VerificationStep, identity)
            if step is not None:
                if step.status == "completed":
                    return step.result
                if step.status == "unknown":
                    raise ExternalCallUnknown()
                if step.status == "unavailable" or (
                    outbound and step.attempts >= MAX_STEP_ATTEMPTS
                ):
                    raise ProviderUnavailable()
            if outbound:
                reservations: dict[str, int] = {outbound: 1}
                if outbound == "model":
                    reservations.update(
                        input_tokens=max(0, input_tokens), output_tokens=max(0, output_tokens)
                    )
                _reserve(run, reservations)
            else:
                reservations = {}
            if step is None:
                step = VerificationStep(run_id=self.run_id, key=step_key, attempts=0)
                db.add(step)
            step.generation = self.generation
            step.outbound = outbound
            step.attempts += 1
            step.status = "reserved"
            step.reservations = reservations
            await db.commit()

        # Recheck live policy after committing the reservation and before any network dispatch.
        try:
            await self.authorize(source_version_ids, outbound=outbound, web_target=web_target)
        except Exception:
            await self._record_step_failure(identity, "unsent")
            raise
        try:
            result = await operation()
        except Exception as exc:
            failure = _model_dispatch_failure(exc) if outbound == "model" else None
            if failure is not None:
                # Record failure classes only. Provider messages may contain supplied source text.
                logger.warning(
                    "model_dispatch_failed run=%s outcome=%s error=%s cause=%s",
                    self.run_id,
                    failure,
                    type(exc).__name__,
                    type(exc.__cause__).__name__,
                )
            await self._record_step_failure(identity, failure)
            if failure == "unknown":
                raise ExternalCallUnknown() from exc
            if failure in ("retry_unsent", "retry_response"):
                raise RetryableProviderError() from exc
            if failure == "rejected":
                raise ProviderUnavailable() from exc
            raise
        async with self.session_factory() as db:
            await begin_write(db)
            run = await self._lease(db)
            step = await db.get(VerificationStep, identity)
            if step is None or step.generation != self.generation or step.status != "reserved":
                raise ExecutionStopped()
            if outbound == "model":
                _settle_model(run, step.reservations, result)
            step.result = result
            step.status = "completed"
            await db.commit()
        return result

    async def _record_step_failure(self, identity: tuple[str, str], failure: str | None) -> None:
        async with self.session_factory() as db:
            await begin_write(db)
            run = await self._lease(db)
            step = await db.get(VerificationStep, identity)
            if step is None or step.generation != self.generation or step.status != "reserved":
                return
            if failure == "unknown":
                step.status = "unknown"
                run.budget = {
                    **run.budget,
                    "unknown_external_calls": run.budget["unknown_external_calls"] + 1,
                }
                append_event(db, run, "progress", progress=run.progress, external_call_unknown=True)
            else:
                step.status = "unavailable" if failure == "rejected" else "failed"
                if failure in ("retry_unsent", "unsent"):
                    _refund_unsent(run, step, refund_attempt=failure == "unsent")
            await db.commit()


def _reserve(run: VerificationRun, reservations: dict) -> None:
    account_runtime(run, utcnow())
    used = dict(run.budget["used"])
    limits = run.budget["limits"]
    if used["active_seconds"] >= limits["active_seconds"]:
        raise BudgetExceeded("active_seconds")
    for key, amount in reservations.items():
        used[key] += amount
        if used[key] > limits[key]:
            raise BudgetExceeded(key)
    run.budget = {**run.budget, "used": used}


def _settle_model(run: VerificationRun, reservations: dict, result: Any) -> None:
    usage = result.get("usage") if isinstance(result, dict) else None
    if not isinstance(usage, dict):
        return
    used = dict(run.budget["used"])
    for key in ("input_tokens", "output_tokens"):
        if type(usage.get(key)) is int and usage[key] >= 0:
            used[key] += usage[key] - reservations[key]
    run.budget = {**run.budget, "used": used}


def _refund_unsent(run: VerificationRun, step: VerificationStep, *, refund_attempt: bool) -> None:
    used = dict(run.budget["used"])
    for key in ("input_tokens", "output_tokens"):
        used[key] -= step.reservations.get(key, 0)
    if refund_attempt:
        step.attempts -= 1
        if step.outbound:
            used[step.outbound] -= 1
    run.budget = {**run.budget, "used": used}


Executor = Callable[[VerificationContext], Awaitable[VerificationResult]]


class VerificationWorker:
    """Claim and resume durable work with a fixed number of in-process slots."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        executor: Executor,
        *,
        concurrency: int = 2,
        poll_interval: float = 1,
        lease_seconds: float = 20,
    ) -> None:
        self.session_factory = session_factory
        self.executor = executor
        self.concurrency = concurrency
        self.poll_interval = poll_interval
        self.lease_seconds = lease_seconds
        self.heartbeat_seconds = min(2, lease_seconds / 3)
        self._tasks: list[asyncio.Task[None]] = []
        self._wake = asyncio.Event()
        self._stopping = False
        self._last_poll = 0.0

    @property
    def running(self) -> bool:
        return bool(self._tasks) and all(not task.done() for task in self._tasks)

    @property
    def responsive(self) -> bool:
        return self.running and time.monotonic() - self._last_poll < max(
            3 * self.poll_interval, self.lease_seconds
        )

    async def start(self) -> None:
        if self.running:
            return
        self._stopping = False
        self._last_poll = time.monotonic()
        self._tasks = [
            asyncio.create_task(self._loop(), name=f"verification-worker-{index + 1}")
            for index in range(self.concurrency)
        ]

    async def stop(self) -> None:
        self._stopping = True
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []

    def wake(self) -> None:
        self._wake.set()

    async def _loop(self) -> None:
        while not self._stopping:
            try:
                processed = await self.run_once()
                self._last_poll = time.monotonic()
                if processed:
                    continue
            except Exception:
                logger.exception("verification_worker_iteration_failed")
            with suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), self.poll_interval)
            self._wake.clear()

    async def claim(self) -> VerificationContext | None:
        selected = settings.writable_verification_partitions
        if selected == frozenset():
            return None
        async with self.session_factory() as db:
            await begin_write(db)
            now = utcnow()
            query = select(VerificationRun).where(
                or_(
                    VerificationRun.status == "queued",
                    (VerificationRun.status == "running")
                    & (VerificationRun.lease_expires_at <= now),
                )
            )
            if selected is not None:
                query = query.where(VerificationRun.partition_id.in_(selected))
            run = await db.scalar(
                query.order_by(VerificationRun.created_at, VerificationRun.id).limit(1)
            )
            if run is None:
                return None
            recovered = run.status == "running"
            if recovered:
                account_runtime(run, now)
                await mark_interrupted_model_steps(db, run)
            if run.executor_version != EXECUTOR_VERSION:
                finish_run(
                    db,
                    run,
                    "failed",
                    reason="executor_incompatible",
                    error_code="EXECUTOR_INCOMPATIBLE",
                )
                await db.commit()
                return None
            if run.budget["used"]["active_seconds"] >= run.budget["limits"]["active_seconds"]:
                finish_run(
                    db, run, "failed", reason="time_budget", error_code="VERIFICATION_TIME_BUDGET"
                )
                await db.commit()
                return None
            run.lease_generation += 1
            pin_parent = (
                run.inputs.get("task_type") == "paper_comparison"
                and run.inputs.get("parent_revision")
            )
            if run.started_at is None and not pin_parent and any(
                build is None for build in run.inputs["source_builds"].values()
            ):
                try:
                    versions = await resolve_sources(
                        db,
                        run.partition_id,
                        selected_versions(run.inputs),
                        user_id=run.created_by,
                    )
                except VerificationNotFound:
                    finish_run(
                        db,
                        run,
                        "failed",
                        reason="access_revoked",
                        error_code="VERIFICATION_ACCESS_REVOKED",
                    )
                    await db.commit()
                    return None
                builds = dict(run.inputs["source_builds"])
                generations = dict(run.inputs["source_generations"])
                for version in versions:
                    if builds[version.id] is None:
                        builds[version.id] = version.active_build_id
                        generations[version.id] = version.active_generation_id
                run.inputs = {
                    **run.inputs,
                    "source_builds": builds,
                    "source_generations": generations,
                }
            run.lease_expires_at = now + timedelta(seconds=self.lease_seconds)
            run.accounted_at = now
            run.started_at = run.started_at or now
            run.status = "running"
            if not recovered and run.progress["stage"] == "queued":
                run.progress = {"stage": "preparing", "completed": 0, "total": None}
            append_event(db, run, "recovered" if recovered else "started", progress=run.progress)
            parent_report = None
            if parent := run.inputs.get("parent_revision"):
                item = await db.get(ArtifactRevision, (parent["artifact_id"], parent["revision"]))
                parent_report = item.report if item else None
            context = VerificationContext(
                run.id,
                run.partition_id,
                run.created_by,
                run.lease_generation,
                run.inputs,
                parent_report,
                self.session_factory,
            )
            await db.commit()
            return context

    async def _renew(self, context: VerificationContext) -> None:
        while True:
            await asyncio.sleep(self.heartbeat_seconds)
            async with self.session_factory() as db:
                await begin_write(db)
                run = await context._lease(db)
                await context._authorize(db, (), None, None)
                now = utcnow()
                account_runtime(run, now)
                run.lease_expires_at = now + timedelta(seconds=self.lease_seconds)
                await db.commit()
                self._last_poll = time.monotonic()

    async def _execute(self, context: VerificationContext) -> None:
        async with self.session_factory() as db:
            run = await context._lease(db)
            remaining = (
                run.budget["limits"]["active_seconds"] - run.budget["used"]["active_seconds"]
            )
        await context.authorize()
        async with asyncio.timeout(remaining):
            result = await self.executor(context)
        await self.publish(context, result)

    async def run_once(self) -> bool:
        context = await self.claim()
        if context is None:
            return False
        heartbeat = asyncio.create_task(self._renew(context))
        executor = asyncio.create_task(self._execute(context))
        try:
            done, _ = await asyncio.wait((heartbeat, executor), return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        except ExecutionStopped:
            pass
        except (VerificationNotFound, ForbiddenError):
            await self._fail(context, "access_revoked", "VERIFICATION_ACCESS_REVOKED")
        except (TimeoutError, BudgetExceeded):
            await self._fail(context, "time_or_usage_budget", "VERIFICATION_BUDGET_EXHAUSTED")
        except NoReadableSourcesError as exc:
            await self._fail(context, "no_readable_source", exc.code)
        except AppError as exc:
            await self._fail(context, "execution_failed", exc.code)
        except asyncio.CancelledError:
            await self._release(context)
            raise
        except Exception as exc:
            logger.error(
                "verification_execution_failed run=%s error_type=%s",
                context.run_id,
                type(exc).__name__,
            )
            await self._fail(
                context, "execution_failed", "VERIFICATION_EXECUTION_FAILED", retry=True
            )
        finally:
            for task in (executor, heartbeat):
                task.cancel()
            await asyncio.gather(executor, heartbeat, return_exceptions=True)
        return True

    async def publish(self, context: VerificationContext, result: VerificationResult) -> None:
        async with self.session_factory() as db:
            await begin_write(db)
            run = await context._lease(db)
            await context._authorize(db, (), None, None)
            report, source_ids, incomplete = await prepare_evidence(db, run, result.report)
            await resolve_sources(db, context.partition_id, source_ids, user_id=context.user_id)
            quality = result.quality
            if run.budget["unknown_external_calls"]:
                incomplete = True
                if "外部调用结果未知。" not in report["unresolved"]:
                    report["unresolved"].append("外部调用结果未知。")
            if incomplete:
                quality = "partial"
            item = await persist_report(db, run, report, source_ids, quality)
            run.artifact_id = item.artifact_id
            run.artifact_revision = item.revision
            run.quality = quality
            finish_run(db, run, "completed", reason=result.stop_reason)
            await db.commit()

    async def _release(self, context: VerificationContext) -> None:
        await self._fail(
            context, "interrupted", "VERIFICATION_INTERRUPTED", retry=True, graceful=True
        )

    async def _fail(
        self,
        context: VerificationContext,
        reason: str,
        code: str,
        *,
        retry: bool = False,
        graceful: bool = False,
    ) -> None:
        async with self.session_factory() as db:
            await begin_write(db)
            try:
                run = await context._lease(db)
            except ExecutionStopped:
                return
            await mark_interrupted_model_steps(db, run)
            if retry and (graceful or run.lease_generation < 3):
                now = utcnow()
                account_runtime(run, now)
                # Leave a recoverable running record and fence the old executor immediately.
                run.lease_expires_at = now
            else:
                finish_run(db, run, "failed", reason=reason, error_code=code)
            await db.commit()
