"""One WebSocket connection, from accept to close: `BaseConnection`, what every protocol served on the realtime
runtime shares, and `Connection`, the realtime door's own protocol (`bast.realtime.protocol`). The GraphQL
subscriptions protocol is `bast.realtime.graphql_ws.GraphQLConnection`.

The realtime door's connection:

1. Accept, then wait `REALTIME_AUTH_TIMEOUT` for the first message, which must be `auth`. Its credential
   becomes the headers REST would see (`Authorization: Bearer`, `X-API-Key`, the organization header), on top
   of the handshake's own headers minus any credential or organization header the handshake carried: a token
   only ever arrives in a message, never in the URL or the handshake. The installed caller steps resolve them
   once now (one request session with `database`), and the connection belongs to that actor and organization
   for its whole life. A refused credential is answered with REST's error body, then closed (`CloseCode`).
2. Count the connection against its actor (`Hub.admit`); one too many is closed 4429.
3. Then read messages one at a time, in order, each within `REALTIME_IDLE_TIMEOUT` of the last.

What the connection sends goes through a queue of `REALTIME_SEND_QUEUE` messages, written by a task of its
own: a client that reads too slowly to keep it below that is closed 1013 rather than buffered for. A close
asked for by another task (a re-check, a full queue) stops the reader at once and nothing more is queued;
messages already queued are written first, then the close frame.

`BaseConnection` holds all of that but the messages themselves: the send queue and its writer, the read loop
with its size and idle limits, turning a credential into a caller (`_establish`) and counting the connection
against its actor, the token's expiry, the periodic and forced re-checks, and the subscribe token bucket. A
protocol supplies `_authenticate_once` (its first message), `_handle` (every later one), `_recheck_subscriptions`
(after a re-check found the caller's roles changed) and `_on_closed` (its own clean-up), and says how a refusal
is reported (`_report_refusal`, `_report_unavailable`) before the connection closes.
"""

import asyncio
import dataclasses
import logging
import random
import time
from collections import Counter
from collections.abc import AsyncGenerator, Iterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager, nullcontext
from typing import TYPE_CHECKING, Any, ClassVar, Final, NoReturn, cast

from pydantic import BaseModel
from starlette.datastructures import Headers
from starlette.websockets import WebSocket

from bast import _json
from bast.actions import Action, ActionSpec
from bast.doors import API_KEY_HEADER, audit_refused_caller, error_details, resolve_caller, retry_after, run_served
from bast.errors import (
    AiUnavailable,
    BastError,
    Busy,
    CredentialExpired,
    InvalidInput,
    PolicyDenied,
    RateLimitUnavailable,
    Unauthenticated,
    bare_copy,
    logged,
)
from bast.hooks import Caller, OrganizationNotFound, get_hooks
from bast.realtime import CloseCode
from bast._client import address_bucket
from bast.realtime.hub import ActorKey
from bast.realtime.protocol import Auth, Call, Ping, ProtocolError, Subscribe, error, exact_input, message, parse, result
from bast.serialization import renderer_of

if TYPE_CHECKING:
    from bast.realtime.runtime import Realtime

logger = logging.getLogger("bast.realtime")

_INTERNAL_MESSAGE: Final = "Internal server error"
_DRAIN_SECONDS: Final = 1.0
"""How long a closing connection waits for its queued messages to be written before the close frame."""
_CALL_GRACE_SECONDS: Final = 1.0
"""How long a closing connection lets a call already running finish before it is cancelled."""
_RECHECK_RETRY_SECONDS: Final = 0.5
"""How long a forced re-check that timed out waits before it tries again (doubling each time)."""
_RECHECK_RETRY_MAX_SECONDS: Final = 5.0
"""The longest such a re-check waits between tries."""
_RECHECK_SPACING_SECONDS: Final = 1.0
"""The least time between two re-checks a refused call asks for (a client calling a forbidden action in a
loop must not make a caller lookup each time)."""

CONNECT_SPEC: Final = ActionSpec(
    name="realtime.connect",
    description="Opening a realtime connection (never run: the caller steps take a spec and ignore it)",
    action_cls=Action,
    input_model=BaseModel,
    output_type=None,
    record_params={},
    resource=None,
    verb="connect",
    policy="authenticated",
    mutates=False,
    audit_reads=True,
    path=None,
    internal=True,
)
"""The spec the caller steps are given when a connection authenticates: no action runs then, and the steps
read only the headers. Not public, so the organization header is honoured (ruling R14 is per action).
`audit_reads`: a credential refused at `auth` is audited as action "realtime.connect" (REST audits it
against the mutation it was sent with; here no action is named yet)."""

RECHECK_SPEC: Final = dataclasses.replace(
    CONNECT_SPEC, name="realtime.recheck", description="Re-checking an open realtime connection's caller", verb="recheck"
)
"""As `CONNECT_SPEC`, for an open connection's re-check: a refusal then is audited as "realtime.recheck"."""

_SUBSCRIBE_BURST: Final = 20
"""Subscribe messages a connection may send at once before `_SUBSCRIBES_PER_SECOND` paces it."""
_SUBSCRIBES_PER_SECOND: Final = 5.0
"""Subscribe messages a connection may send per second, sustained; past it one is answered `rate_limited`."""


CHECK_BUSY: Final = "Too many checks are waiting for the database; try again in a moment"
"""The message of a subscribe check, or a subscription re-check, that had no turn and answer within the bound."""


class CheckTimedOut(Busy):
    """A subscribe check or subscription re-check did not get a turn and finish within the bound (`turn`):
    answered `busy`, as a busy database is, but logged where it timed out rather than as a lock wait."""

    default_message = CHECK_BUSY


class TurnTimedOut(Exception):
    """`turn`'s own bound passed: no turn, or no answer within it. Not a TimeoutError, so a timeout raised by
    the work itself (a database driver's) is never taken for a busy process."""


@asynccontextmanager
async def turn(slots: asyncio.Semaphore, seconds: float) -> AsyncGenerator[None]:
    """A turn of the process-wide `slots` for the block, all within `seconds` from now: the wait for the turn
    counts against the bound, so checks stalled on the database holding every turn cannot hold the next one
    past it. `TurnTimedOut` past it (the turn, if taken, is given back)."""
    bound = asyncio.timeout(seconds)
    try:
        async with bound:
            async with slots:
                yield
    except TimeoutError:
        if bound.expired():
            raise TurnTimedOut() from None
        raise


class _Stop(Exception):
    """The reader stops: the client left, or the connection is closing."""


class BaseConnection:
    """One connection, whatever its protocol (see the module docstring)."""

    subprotocol: ClassVar[str | None] = None
    """The WebSocket subprotocol the protocol is served as: a client must offer it (`Realtime.endpoint`)."""
    _idle_ping: ClassVar[bytes | None] = None
    """Sent once after half `REALTIME_IDLE_TIMEOUT` of the client's silence, when the protocol has a ping of its
    own the client answers (graphql-transport-ws clients do not ping by default)."""

    def __init__(self, websocket: WebSocket, runtime: "Realtime") -> None:
        self._ws = websocket
        self._runtime = runtime
        self._settings = runtime.settings
        self._outbox: asyncio.Queue[bytes] = asyncio.Queue(maxsize=self._settings.realtime_send_queue)
        self._closing: tuple[int, str] | None = None
        self._close_event = asyncio.Event()
        self._client_left = False
        self.client: str | None = websocket.client.host if websocket.client else None
        self.headers: Headers = Headers()
        self.caller: Caller = Caller()
        self.key: ActorKey | None = None
        self.subscriptions: set[str] = set()
        """The realtime channels this connection receives publications on (always empty for another protocol)."""
        self.held: Counter[str] = Counter()
        """Channels being re-checked for a caller whose roles changed (`Connection._recheck_subscriptions`): no
        publication on them is sent until the check passes; one that fails drops the channel."""
        self.pending: str | None = None
        """The client address bucket this connection counts against until it authenticates (`Realtime`)."""
        self._subscribe_tokens = float(_SUBSCRIBE_BURST)
        self._subscribe_refilled = time.monotonic()
        self.expires_at: int | None = None
        """When the access token the connection authenticated with expires (Unix seconds)."""
        self._watchers: list[asyncio.Task[None]] = []
        self._rechecking: asyncio.Task[None] | None = None
        self.unresolved = False
        """The last re-check of the caller ended with an error that is no refusal (the database down): the
        connection is kept as the caller it had until one succeeds (`recheck`)."""
        self._recheck_again = False
        self._last_recheck = float("-inf")
        self._stopped = False

    # --- lifetime ------------------------------------------------------------------------------------

    @property
    def closing(self) -> bool:
        return self._closing is not None

    @property
    def rechecking(self) -> "asyncio.Task[None] | None":
        """The re-check of the caller running now (`recheck_soon`), until it ends; else None."""
        task = self._rechecking
        return task if task is not None and not task.done() else None

    async def serve(self) -> None:
        await self._ws.accept(subprotocol=self.subprotocol)
        writer = asyncio.create_task(self._write())
        reader = asyncio.create_task(self._read())
        closer = asyncio.ensure_future(self._close_event.wait())
        try:
            await asyncio.wait({reader, closer}, return_when=asyncio.FIRST_COMPLETED)
            if not reader.done():  # closing from elsewhere while a message is handled: let it finish, briefly
                await asyncio.wait({reader}, timeout=_CALL_GRACE_SECONDS)
            if reader.done():
                reader.result()
        except _Stop:
            pass
        except Exception:
            logger.exception("Unhandled error on a realtime connection")
            self.close_soon(1011, "Internal error")
        finally:
            self._stopped = True  # no re-check starts from here on
            closer.cancel()
            tasks = [reader, *self._watchers]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            try:
                await self._on_closed()
            except Exception:  # a protocol's clean-up failing must not keep the connection counted or undrained
                logger.exception("Cleaning up a closed realtime connection failed")
            if self._rechecking is not None:  # a caller lookup: let it end (bounded) rather than cut it mid-query
                await asyncio.wait({self._rechecking}, timeout=_DRAIN_SECONDS)
                self._rechecking.cancel()
                await asyncio.gather(self._rechecking, return_exceptions=True)
            if self.key is not None:
                self._runtime.hub.remove(self.key, self)
            await self._finish(writer)

    async def _read(self) -> None:
        await self._authenticate()
        self._watch()
        while True:
            text = await self._next(self._settings.realtime_idle_timeout, "Idle for too long", ping=self._idle_ping)
            await self._handle(text)

    async def _on_closed(self) -> None:
        """The protocol's own clean-up once the reader and watchers have stopped (before the Hub forgets the
        connection and the queue is drained)."""

    def close_soon(self, code: int, reason: str) -> None:
        """Close the connection with `code`: the reader stops at once, and nothing more is queued."""
        if self._closing is None:
            self._closing = (code, reason)
            self._close_event.set()

    def send(self, data: bytes) -> None:
        """Queue `data` for the client; a full queue closes the connection 1013 (never blocks)."""
        if self._closing is not None:
            return
        try:
            self._outbox.put_nowait(data)
        except asyncio.QueueFull:
            logger.info("A realtime client read too slowly: closed (%d messages waiting)", self._outbox.qsize())
            self.close_soon(CloseCode.SLOW_CLIENT, "Too slow")

    async def _write(self) -> None:
        while True:
            data = await self._outbox.get()
            try:
                await self._ws.send_text(data.decode())
            except Exception:
                self._client_left = True
                self._close_event.set()
                return
            finally:
                self._outbox.task_done()

    async def _finish(self, writer: "asyncio.Task[None]") -> None:
        """Write what is queued (bounded), then the close frame (bounded): a stalled client never keeps the
        handler. Cancelled (server shutdown), the writer is still stopped."""
        code, reason = self._closing or (1000, "")
        try:
            if not self._client_left and code != CloseCode.SLOW_CLIENT:
                try:
                    await asyncio.wait_for(self._outbox.join(), _DRAIN_SECONDS)
                except TimeoutError:
                    pass
        finally:
            writer.cancel()
            await asyncio.gather(writer, return_exceptions=True)
        if not self._client_left:
            try:
                await asyncio.wait_for(self._ws.close(code, reason), _DRAIN_SECONDS)
            except Exception:  # the client left, or stalled, in the meantime
                pass

    async def _next(self, timeout: float, idle_reason: str, *, ping: bytes | None = None) -> str:
        """The client's next text message, within `timeout`; `_Stop` when the connection ends instead. With
        `ping`, it is sent once after half of `timeout` passed in silence."""
        receiver = asyncio.ensure_future(self._ws.receive())
        closer = asyncio.ensure_future(self._close_event.wait())
        waiting = {receiver, closer}
        try:
            if ping is None:
                done, _ = await asyncio.wait(waiting, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            else:
                half = timeout / 2
                done, _ = await asyncio.wait(waiting, timeout=half, return_when=asyncio.FIRST_COMPLETED)
                if not done:
                    self.send(ping)
                    done, _ = await asyncio.wait(waiting, timeout=timeout - half, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (receiver, closer):
                if not task.done():
                    task.cancel()
        if receiver not in done:
            if closer not in done:
                self.close_soon(CloseCode.TIMEOUT, idle_reason)
            raise _Stop
        received = receiver.result()
        if received["type"] == "websocket.disconnect":
            self._client_left = True
            raise _Stop
        text = received.get("text")
        if text is None:
            self.close_soon(CloseCode.BAD_MESSAGE, "Send JSON text frames, not binary")
            raise _Stop
        limit = self._settings.realtime_max_message_bytes
        if len(text) > limit or (len(text) * 4 > limit and len(text.encode()) > limit):
            self.close_soon(CloseCode.TOO_BIG, "Message too big")
            raise _Stop
        return text

    # --- authenticating ------------------------------------------------------------------------------

    async def _authenticate(self) -> None:
        try:
            await self._authenticate_once()
        finally:
            self._runtime.authenticated(self)

    async def _authenticate_once(self) -> None:
        """Read the protocol's first message(s) and `_establish` the caller, or refuse (`_refuse`)."""
        raise NotImplementedError

    async def _told(self, caller: Caller) -> tuple[Any, Any]:
        """What the client is told its caller is: the actor's id and the organization, as public ids when
        the app has them (`bast.models.ids.told_caller`)."""
        actor = caller.actor
        if "database" not in get_hooks().features:
            return actor.id, caller.organization_id
        from bast.models.ids import told_caller

        return await told_caller(actor.type, actor.id, caller.organization_id)

    async def _establish(self, auth: Auth) -> Caller:
        """Resolve `auth`'s credential (`_resolve_credential`), count the connection against its actor, and
        keep what it authenticated as for the connection's life."""
        headers = self._headers_for(auth)
        caller = await self._resolve_credential(headers)
        key = _actor_key(caller, self._runtime.client_address(self.client, self._ws.headers))
        if not self._runtime.hub.admit(key, self):
            self._refuse(CloseCode.TOO_MANY_CONNECTIONS, "too_many_connections", "Too many open connections")
        self.key, self.caller, self.headers = key, caller, headers
        if auth.token is not None:
            from bast.auth.tokens import access_token_expiry

            self.expires_at = access_token_expiry(auth.token)
        return caller

    async def _resolve_credential(self, headers: Headers) -> Caller:
        """The caller `headers` stand for (`Realtime.resolve`, which audits a refusal as "realtime.connect");
        a refusal closes the connection: 4401 for a credential refused, 4403 for an organization the caller may
        not act in (`PolicyDenied`, or `OrganizationNotFound` with `ORGANIZATION_REFUSAL=not_found`), 4400 for another client error, 1011 when the server could not tell."""
        try:
            return await self._runtime.resolve(headers, client=self.client)
        except Unauthenticated as exc:
            self._refuse(CloseCode.UNAUTHENTICATED, exc.code, exc.message, error_details(exc))
        except (PolicyDenied, OrganizationNotFound) as exc:  # `ORGANIZATION_REFUSAL=not_found`: not ours, 404
            self._refuse(CloseCode.FORBIDDEN, exc.code, exc.message, error_details(exc))
        except BastError as exc:
            if exc.status >= 500 or isinstance(exc, Busy):
                self._unavailable(exc)
            self._refuse(CloseCode.BAD_MESSAGE, exc.code, exc.message, error_details(exc))
        except Exception:
            logger.exception("Unhandled error authenticating a realtime connection")
            self._unavailable(None)

    def _refuse(self, code: int, error_code: str, text: str, details: object = None) -> NoReturn:
        """Report the refusal as the protocol does (`_report_refusal`), then close with `code`."""
        self._report_refusal(error_code, text, details)
        self.close_soon(code, text[:100])
        raise _Stop

    def _unavailable(self, exc: BastError | None) -> NoReturn:
        """The server could not authenticate the connection (`exc`, or an unexpected error when None): report
        it as the protocol does, then close 1011."""
        self._report_unavailable(exc)
        self.close_soon(1011, "Try again" if exc is not None else "Internal error")
        raise _Stop

    def _report_refusal(self, error_code: str, text: str, details: object) -> None:
        """What the client is sent before a refusal closes the connection: nothing, unless the protocol says."""

    def _report_unavailable(self, exc: BastError | None) -> None:
        """What the client is sent before a server error closes the connection: nothing, unless the protocol
        says."""

    def _headers_for(self, auth: Auth) -> Headers:
        """The handshake's headers without any credential, cookie or organization header, plus the `auth`
        message's. Cookies go too: a browser sends them to a socket any page opens (WebSockets are not bound by
        CORS), so a caller step that reads one must never see them here."""
        stripped = {
            b"authorization",
            b"cookie",
            API_KEY_HEADER.encode(),
            self._settings.organization_header.lower().encode("latin-1"),
        }
        raw = [(name, value) for name, value in self._ws.headers.raw if name.lower() not in stripped]
        if auth.token is not None:
            raw.append((b"authorization", f"Bearer {auth.token}".encode("latin-1", "replace")))
        if auth.api_key is not None:
            raw.append((API_KEY_HEADER.encode(), auth.api_key.encode("latin-1", "replace")))
        if auth.organization is not None:
            raw.append((self._settings.organization_header.lower().encode("latin-1"), str(auth.organization).encode()))
        return Headers(raw=raw)

    # --- re-checking the caller ---------------------------------------------------------------------

    def _watch(self) -> None:
        """Close at the token's expiry, and re-check the caller every `REALTIME_RECHECK_INTERVAL`."""
        self._watchers.append(asyncio.create_task(self._recheck_every(self._settings.realtime_recheck_interval)))
        if self.expires_at is not None:
            self._watchers.append(asyncio.create_task(self._expire(self.expires_at)))

    async def _expire(self, at: int) -> None:
        try:
            delay = at - time.time()
        except OverflowError:  # an integer `exp` too large for a float: it never comes (`decode_access_claims`)
            return
        await asyncio.sleep(max(0.0, delay))
        self.close_soon(CloseCode.EXPIRED, "Token expired")

    async def _recheck_every(self, interval: float) -> None:
        for delay in recheck_delays(interval):
            await asyncio.sleep(delay)
            self.recheck_soon(force=True)  # in the one re-check task, which a closing connection lets finish

    def recheck_soon(self, *, force: bool = False) -> None:
        """Re-check the caller in a task of its own. `force` (a credential is known to have changed): at once,
        or straight after the re-check running now (which may have read the credential before the change).
        Else (a refused call): unless one is running, or one ran within `_RECHECK_SPACING_SECONDS`."""
        if self.key is None or self.closing or self._stopped:
            return
        if self._rechecking is not None and not self._rechecking.done():
            if force:
                self._recheck_again = True
            return
        now = time.monotonic()
        if not force and now - self._last_recheck < _RECHECK_SPACING_SECONDS:
            return
        self._last_recheck = now
        self._rechecking = asyncio.create_task(self._rechecks(force))

    async def _rechecks(self, force: bool) -> None:
        """Re-check until done. One a refused call asked for (`force` False) is best effort: skipped when every
        credential turn is taken, so calls refused in a loop never take turns from a revocation. A forced one that
        had no turn and answer within the bound is retried, backing off, until it runs or the connection closes:
        a revocation is delayed by a busy process, never dropped."""
        delay = _RECHECK_RETRY_SECONDS
        while True:
            self._recheck_again = False
            done = await self.recheck(optional=not force)
            if self.closing or self._stopped:
                return
            if not done and force:
                await asyncio.sleep(delay)
                delay = min(delay * 2, _RECHECK_RETRY_MAX_SECONDS)
                continue
            if not self._recheck_again:
                return
            force = True  # a credential changed meanwhile

    async def recheck(self, *, optional: bool = False) -> bool:
        """Resolve the caller again from the connection's headers: refused, the connection closes (4440 past
        the token's expiry or refused with `CredentialExpired`, else 4441; 4442 when it may no longer act in the
        organization). An error that is no refusal (the database down) is logged and the connection kept as the
        caller it had: the next re-check tries again (and sees any role change then), and every call re-resolves
        anyway.
        A caller whose roles changed has its subscriptions checked again; one it may no longer hold, or whose
        check fails with any error, is dropped (`unsubscribed` with no id). False when it had no turn and answer
        within `Realtime.event_timeout` (the caller is then neither refused nor replaced); `optional`: skipped
        (True) when no turn is free."""
        if self.closing:
            return True
        if optional and self._runtime.credential_slots.locked():
            return True
        try:
            # Turns of their own, process-wide: subscription re-checks holding every `recheck_slots` turn on a
            # stalled database never make a revoked credential wait. The bound covers the wait for the turn.
            async with turn(self._runtime.credential_slots, self._runtime.event_timeout):
                caller = await self._runtime.resolve(self.headers, RECHECK_SPEC, client=self.client)
            kept = caller.actor.credential_refusal
            if kept is not None and self.caller.actor.type != "anonymous":
                # A credential step kept the refusal (`refusal_is_anonymous`): a signed-in connection never turns
                # anonymous; it is refused as without the opt-in.
                raise bare_copy(kept)
        except Unauthenticated as refused:
            expired = self.expires_at is not None and time.time() >= self.expires_at
            if expired or isinstance(refused, CredentialExpired):  # an app's step may say so itself
                self.close_soon(CloseCode.EXPIRED, "Token expired")
            else:
                self.close_soon(CloseCode.REVOKED, "Credential revoked")
            return True
        except (PolicyDenied, OrganizationNotFound):
            self.close_soon(CloseCode.REMOVED, "No longer allowed in the organization")
            return True
        except TurnTimedOut:
            logger.warning("Re-checking a realtime connection's caller ran past %ss", self._runtime.event_timeout)
            return False
        except Exception:
            logger.exception("Re-checking a realtime connection's caller failed; the connection is kept")
            self.unresolved = True
            return True
        self.unresolved = False
        if caller.actor != self.caller.actor or caller.organization_id != self.caller.organization_id:
            if (caller.actor.type, caller.actor.id, caller.organization_id) != (
                self.caller.actor.type, self.caller.actor.id, self.caller.organization_id
            ):  # cannot happen with the built-in steps: never let a connection change hands
                self.close_soon(CloseCode.REVOKED, "Credential changed")
                return True
            self.caller = caller
            await self._recheck_subscriptions()
        return True

    async def _recheck_subscriptions(self) -> None:
        """Check the subscriptions again for the caller a re-check found with changed roles."""
        raise NotImplementedError

    # --- messages ------------------------------------------------------------------------------------

    async def _handle(self, text: str) -> None:
        """Handle one client message after authentication; raise `_Stop` to end the connection."""
        raise NotImplementedError

    def _take_subscribe_token(self) -> bool:
        """A per-connection token bucket: each subscribe check costs a database read, so a client cannot
        loop subscribe and unsubscribe as fast as it can send."""
        now = time.monotonic()
        self._subscribe_tokens = min(
            float(_SUBSCRIBE_BURST), self._subscribe_tokens + (now - self._subscribe_refilled) * _SUBSCRIBES_PER_SECOND
        )
        self._subscribe_refilled = now
        if self._subscribe_tokens < 1:
            return False
        self._subscribe_tokens -= 1
        return True


class Connection(BaseConnection):
    """One connection to the realtime door (see the module docstring)."""

    # --- authenticating ------------------------------------------------------------------------------

    async def _authenticate_once(self) -> None:
        text = await self._next(self._settings.realtime_auth_timeout, "No auth message in time")
        try:
            first = parse(text, max_depth=self._settings.request_max_json_depth)
        except ProtocolError as exc:
            self._refuse(CloseCode.BAD_MESSAGE, "bad_request", exc.message)
        if not isinstance(first, Auth):
            self._refuse(CloseCode.BAD_MESSAGE, "bad_request", "The first message must be auth")
        caller = await self._establish(first)
        actor = caller.actor
        actor_id, organization = await self._told(caller)
        self.send(message("ready", actor={"type": actor.type, "id": actor_id}, organization=organization))

    def _report_refusal(self, error_code: str, text: str, details: object) -> None:
        self.send(error(None, error_code, text, details))

    def _report_unavailable(self, exc: BastError | None) -> None:
        if exc is not None:
            self._send_error(None, exc, "realtime.connect")
        else:
            self.send(error(None, "internal_error", _INTERNAL_MESSAGE, None))

    # --- re-checking the caller ---------------------------------------------------------------------

    async def _recheck_subscriptions(self) -> None:
        """Check each channel again for the caller a re-check found with changed roles, one after another, each
        within `Realtime.event_timeout` (its wait for a turn of `recheck_slots` included). Every channel is held
        from the start (`held`, before anything can be delivered as the new caller): a publication on it is
        not sent until its check passes, so a demoted member receives nothing the old roles allowed meanwhile.
        Each subscription refused as the new caller is dropped (`unsubscribed`, id null). One whose check
        cannot run (the database down, past the bound, any other error) is dropped the same way and logged: it
        fails closed, since `self.caller` is already the new caller and no later re-check would see a role
        change to check it again. The client may subscribe again, and is checked then."""
        channels = sorted(self.subscriptions)
        waiting = list(channels)
        self.held.update(channels)
        try:
            for channel in channels:
                try:
                    if not await self._still_allowed(channel) and channel in self.subscriptions:  # not left meanwhile
                        self._unsubscribe(channel)
                        self.send(message("unsubscribed", id=None, channel=channel))
                finally:
                    waiting.remove(channel)
                    self._release(channel)
        finally:
            for channel in waiting:  # cancelled (the connection closing): release what this re-check still holds
                self._release(channel)

    async def _still_allowed(self, channel: str) -> bool:
        """Whether `channel` passes its check as the connection's caller, in a turn of `recheck_slots`: False
        when refused (or no answer within the bound: `CheckTimedOut`), and when the check cannot run at all
        (logged)."""
        try:
            await self._check_channel(channel, self._runtime.recheck_slots)
        except BastError:
            return False
        except Exception:
            logger.exception("Re-checking a realtime subscription failed; it is dropped")
            return False
        return True

    def _release(self, channel: str) -> None:
        self.held[channel] -= 1
        if self.held[channel] <= 0:
            del self.held[channel]

    async def _check_channel(self, channel: str, slots: asyncio.Semaphore) -> None:
        """Check `channel` for the connection's caller in a turn of the process-wide `slots`; again for the new
        one if a re-check replaced it meanwhile (a re-check only sees the subscriptions held when it started).
        `CheckTimedOut` when the turn and the check took longer than `Realtime.event_timeout`."""
        runtime = self._runtime
        provider = get_hooks().session
        while True:
            caller = self.caller
            try:
                async with turn(slots, runtime.event_timeout):
                    session: AbstractAsyncContextManager[None] = (
                        nullcontext() if provider is None else provider.request()
                    )
                    async with session:
                        await runtime.check_subscribe(channel, caller.actor, caller.organization_id)
            except TurnTimedOut:
                logger.warning("Checking a realtime subscription ran past %ss", runtime.event_timeout)
                raise CheckTimedOut() from None
            if self.caller is caller:
                return

    # --- messages ------------------------------------------------------------------------------------

    async def _handle(self, text: str) -> None:
        try:
            received = parse(text, max_depth=self._settings.request_max_json_depth)
        except ProtocolError as exc:
            self.send(error(exc.id, "bad_request", exc.message, None))
            return
        if isinstance(received, Auth):
            self.close_soon(CloseCode.BAD_MESSAGE, "Already authenticated")
            raise _Stop
        if isinstance(received, Ping):
            self.send(message("pong", id=received.id))
            return
        if isinstance(received, Call):
            await self._call(received, text)
            return
        if isinstance(received, Subscribe):
            await self._subscribe(received)
            return
        self._unsubscribe(received.channel)
        self.send(message("unsubscribed", id=received.id, channel=received.channel))

    async def _subscribe(self, request: Subscribe) -> None:
        """Subscribe to `request.channel` once its check passes (`Realtime.check_subscribe`), within
        `REALTIME_MAX_SUBSCRIPTIONS`. Subscribing again to a channel already held is answered at once."""
        channel = request.channel
        if channel not in self.subscriptions:
            if not self._take_subscribe_token():
                self.send(error(request.id, "rate_limited", "Too many subscribe messages: slow down", None))
                return
            limit = self._settings.realtime_max_subscriptions
            if len(self.subscriptions) >= limit:
                self.send(error(request.id, "bad_request", f"At most {limit} subscriptions per connection", None))
                return
            try:
                await self._check_channel(channel, self._runtime.subscribe_slots)
            except BastError as exc:
                self._send_error(request.id, exc, f"subscribe {channel}")
                return
            except Exception:
                logger.exception("Unhandled error subscribing to a realtime channel")
                self.send(error(request.id, "internal_error", _INTERNAL_MESSAGE, None))
                return
            if self.closing:
                return
            self.subscriptions.add(channel)
            self._runtime.hub.subscribe(channel, self)
        self.send(message("subscribed", id=request.id, channel=channel))

    def _unsubscribe(self, channel: str) -> None:
        self.subscriptions.discard(channel)
        self._runtime.hub.unsubscribe(channel, self)

    async def _call(self, call: Call, text: str) -> None:
        """Run `call` as the REST door runs a request (`bast.rest.handle`): one request session (with
        `database`), the caller resolved again from the connection's headers (so an expired, revoked or removed
        caller is refused here even before a re-check closes the connection), a refused caller audited, then
        `run_served(..., via="websocket")`, whose result is rendered inside the action's context. Errors are
        REST's error body. For an action whose input holds a `Decimal`, the input is read again from the frame
        `text` exactly, as REST and MCP read it (`bast._json.exact_input`); a frame too costly to read so is
        answered with a call error and the connection stays open."""
        spec = self._runtime.specs.get(call.action)
        if spec is None:
            self.send(error(call.id, "not_found", "Unknown action", None))
            return
        if spec.upload_params:  # files arrive as multipart, which only REST takes
            self.send(error(call.id, "unsupported_media_type", "This action takes file uploads: call it over REST", None))
            return
        if spec.takes_decimal:
            costly = False
            try:
                call = dataclasses.replace(call, input=exact_input(text, spec.input_model))
            except _json.JSONTooCostly:
                costly = True
            except ProtocolError as exc:
                self.send(error(call.id, "bad_request", exc.message, None))
                return
            if costly:  # outside the handler: the error is not kept
                self._send_error(call.id, InvalidInput(_json.TOO_COSTLY_MESSAGE), spec.name)
                return
        provider = get_hooks().session
        # As on REST: a read-only action's request session starts read-only (no extra round trip on PostgreSQL).
        session: AbstractAsyncContextManager[None] = (
            nullcontext() if provider is None else provider.request(read_only=not spec.mutates)
        )
        try:
            async with session:
                try:
                    caller = await resolve_caller(spec, self.headers, self._settings, raw_input=call.input)
                except BastError as exc:
                    await audit_refused_caller(spec, self.headers, self._settings, exc, "websocket", raw_input=call.input, client=self.client)
                    raise
                body = await run_served(
                    spec, call.input, caller, via="websocket", headers=self.headers, client=self.client, render=renderer_of(spec)
                )
        except BastError as exc:
            self._send_error(call.id, exc, spec.name)
            if isinstance(exc, Unauthenticated | PolicyDenied | OrganizationNotFound):
                self._runtime.recheck_soon(self)
            return
        except Exception as exc:
            logger.exception(
                "Unhandled error in action %s", spec.name, extra=logged(exc, via="websocket", action=spec.name)
            )
            self.send(error(call.id, "internal_error", _INTERNAL_MESSAGE, None))
            return
        self.send(result(call.id, body))

    def _send_error(self, id: str | None, exc: BastError, action: str) -> None:
        """REST's error body for `exc` (`bast.rest.error_response`'s rules): a server error never shows its
        message; Busy is answered as it is and logged without a traceback; `retry_after` is in the details."""
        if isinstance(exc, Busy):
            if not isinstance(exc, RateLimitUnavailable | CheckTimedOut | AiUnavailable):  # logged where they happen
                logger.warning("Action %s: the database was busy (a lock wait or a statement timed out)", action)
            wait = retry_after(exc)  # none when a model outage did not say when
            self.send(error(id, exc.code, exc.message, {"retry_after": wait} if wait is not None else None))
            return
        if exc.status >= 500:
            logger.error(
                "Server error in action %s", action, exc_info=exc, extra=logged(exc, via="websocket", action=action)
            )
            self.send(error(id, "internal_error", _INTERNAL_MESSAGE, None))
            return
        details = error_details(exc)
        wait = retry_after(exc)
        if wait is not None:
            base = cast(dict[str, Any], details) if isinstance(details, dict) else {}
            details = {**base, "retry_after": wait}
        self.send(error(id, exc.code, exc.message, details))


def recheck_delays(interval: float, rng: random.Random | None = None) -> Iterator[float]:
    """The waits between one connection's periodic re-checks: a random start in the second half of the first
    `interval` (not straight after the lookup `auth` just made), then `interval` ±10 %. Connections opened together (a deploy, a reconnect storm) do not re-check
    together."""
    pick = rng or random.Random()
    yield pick.uniform(0.5 * interval, interval)
    while True:
        yield interval * pick.uniform(0.9, 1.1)


def _actor_key(caller: Caller, client: str | None) -> ActorKey:
    actor = caller.actor
    if actor.type == "anonymous" or actor.id is None:
        return ("anonymous", address_bucket(client))  # an IPv6 client by its /64, as the rate limiter counts
    return (actor.type, actor.id)
