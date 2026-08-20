from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import shutil
import sys
import time
from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from itertools import groupby
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Final, Mapping, Sequence
from urllib.parse import parse_qs, unquote
from dotenv import load_dotenv
import httpx

import chess
import chess.engine

# override=True: .env is the authoritative configuration source. Without it,
# persistent shell env vars from an old session (e.g. a previously set
# bet=5000) win over .env and changes there never take effect.
load_dotenv(override=True)

# ---- API Urko ----
API_BASE: Final = "https://api.urko.io"
GAME_ORIGIN: Final = "https://game.urko.io"
API_TIMEOUT: Final = 25.0
# The api.urko.io gateway occasionally replies 502 with an HTML body, not JSON.
# It's transient: the same request succeeds moments later.
API_RETRY_STATUS: Final = frozenset({408, 425, 429, 500, 502, 503, 504, 520, 522, 524})
API_RETRIES: Final = 10
API_RETRY_DELAY: Final = 1.0
API_RETRY_BACKOFF: Final = 2.0
API_RETRY_MAX_DELAY: Final = 8.0
USER_AGENT: Final = (
    "Mozilla/5.0 (Linux; Android 9; K) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.6367.82 Mobile Safari/537.36"
)

# ---- Game parameters ----
GAME_CHESS: Final = "ajedrez"
MODE_RAPID: Final = "rapida"
DEFAULT_BET: Final = 2_000
SEAT_WHITE: Final = 0

# ---- Account data source ----
# One line = one account (initData/tgWebAppData string), and line N of
# proxies.txt is used for account N.
ACCOUNTS_FILE: Final = "data.txt"
PROXIES_FILE: Final = "proxies.txt"
# PLAY_PER_ACCOUNT=0 means play continuously until gold drops below the bet.
UNLIMITED_PLAYS: Final = 0
DEFAULT_PLAYS_PER_ACCOUNT: Final = 1
# WORKERS=1 (default) = accounts run one after another; higher = concurrent
# accounts, capped by this number.
DEFAULT_WORKERS: Final = 1
DELAY_BETWEEN_GAMES: Final = 3.0

STATE_SEARCHING: Final = "buscando"
STATE_PLAYING: Final = "jugando"
STATE_FINISHED: Final = "fin"
WINNER_WHITE: Final = "b"
WINNER_BLACK: Final = "n"

OUTCOME_WIN: Final = "win"
OUTCOME_LOSS: Final = "loss"
OUTCOME_DRAW: Final = "draw"
OUTCOME_UNKNOWN: Final = "unknown"

# ---- Timing ----
JOIN_WAIT_TIMEOUT: Final = 180.0  # wait limit for an opponent to join
TURN_WAIT_TIMEOUT: Final = 150.0  # wait limit for the opponent to move
POLL_MIN_DELAY: Final = 0.4  # bot opponents reply within milliseconds
POLL_MAX_DELAY: Final = 2.0
POLL_BACKOFF: Final = 1.5
SEARCH_POLL_DELAY: Final = 2.0

# Reconciliation of /v1/game/mover after a transient failure.
MOVE_ATTEMPTS: Final = 10
MOVE_CONFIRM_POLLS: Final = 3
MOVE_CONFIRM_DELAY: Final = 0.6
# How long to wait for the server to send `fin` after we run out of legal
# moves (checkmate/stalemate) before falling back to the local verdict.
FINISH_WAIT_TIMEOUT: Final = 15.0
# /v1/game/entrar sometimes answers "table busy, retry" when the matchmaking
# table is full. That's an explicit rejection (gold not deducted), so it's safe
# to retry — unlike a 502, which could mask a successful join.
JOIN_TABLE_BUSY_ATTEMPTS: Final = 10
JOIN_TABLE_BUSY_DELAY: Final = 2.0
# A transient gateway failure on entrar (timeout/502) is retried too, but only
# after /v1/game/mias shows no live game in `partidas`: the failed call may
# already have joined a game, and a blind resend could join a second game and
# deduct the bet twice. When a live game IS listed, it is adopted and played
# (same recovery the official client's verMias() does).
JOIN_TRANSIENT_ATTEMPTS: Final = 10

# ---- Engine providers ----
ENGINE_URL: Final = "https://chess-api.com/v1"
STOCKFISH_ONLINE_URL: Final = "https://stockfish.online/api/s/v2.php"
LICHESS_CLOUD_EVAL_URL: Final = "https://lichess.org/api/cloud-eval"
CHESSDB_URL: Final = "https://www.chessdb.cn/cdb.php"
# Optional local Stockfish. When STOCKFISH_LOCAL=true the bot prefers a local
# binary (no rate limit, no network) and falls back to the online engines only
# when the binary is missing or fails. STOCKFISH_PATH overrides the search.
LOCAL_STOCKFISH_CANDIDATES: Final = (
    "stockfish/stockfish/stockfish-windows-x86-64-avx2.exe",
)
ENGINE_DEPTH: Final = 12
ENGINE_MAX_THINKING_MS: Final = 100
ENGINE_TIMEOUT: Final = 20.0
ENGINE_RETRIES: Final = 10
ENGINE_RETRY_DELAY: Final = 1.0
ENGINE_RETRY_BACKOFF: Final = 2.0
ENGINE_RETRY_MAX_DELAY: Final = 8.0
# When several providers are combined in a round-robin, each one gets fewer
# retries so a rate-limited provider fails over to the next one quickly instead
# of burning the whole backoff window on a quota error.
ENGINE_ROUNDROBIN_RETRIES: Final = 2
# Circuit breaker for the round-robin: a provider that raised EngineError
# (rate limit, outage) is skipped entirely for this long instead of being
# retried on every single move. Cache misses (EngineMissError) never count —
# they are expected, not failures.
ENGINE_PROVIDER_COOLDOWN: Final = 300.0

# ---- Transport ----
# Some networks' resolver returns NAT64 addresses (64:ff9b::/96) alongside A
# records. If that IPv6 path isn't actually routable, connect hangs until
# timeout and httpx reports it as ConnectTimeout with an empty `str(err)`.
# Forcing an IPv4 socket avoids that path.
FORCE_IPV4: Final = True
CONNECT_RETRIES: Final = 10

FILE_NAMES: Final = "abcdefgh"

# ---- Logging ----
# The account label is used on every log line so output from several accounts
# played in sequence can still be told apart.
DEFAULT_ACCOUNT_LABEL: Final = "account 1"
LOG_FORMAT: Final = "[%(asctime)s] [%(account)s] %(message)s"
LOG_TIME_FORMAT: Final = "%H:%M:%S"
# FEN and engine picks are verbose, so they go here instead of the console.
# The console stays clean; the file keeps the full transcript for post-mortem
# debugging when something goes wrong.
DEBUG_LOG_FILE: Final = "chess.log"
# The transcript is rotated (5 MB x 3 backups) so an unattended run can't fill
# the disk; CHESS_LOG_FILE redirects it (the test suite uses that to keep its
# output out of the production log).
LOG_FILE_MAX_BYTES: Final = 5 * 1024 * 1024
LOG_FILE_BACKUPS: Final = 3
LOG_FILE_FORMAT: Final = "[%(asctime)s] [%(account)s] %(levelname)s: %(message)s"
LOG_FILE_TIME_FORMAT: Final = "%Y-%m-%d %H:%M:%S"
# httpx logs one "HTTP Request: POST ... 200 OK" line per request. Here every
# request that matters already has its own log line, so the httpx line only
# makes the output hard to read.
NOISY_LOGGERS: Final = ("httpx", "httpcore", "hpack")

# ContextVar, not a plain attribute: its value is read by the logging filter
# when a record is created, so the label follows the account switch without
# having to thread the label through every function.
current_account: ContextVar[str] = ContextVar(
    "current_account", default=DEFAULT_ACCOUNT_LABEL
)

log = logging.getLogger("chess")


class AccountFilter(logging.Filter):
    """Provide the `account` field for `LOG_FORMAT`.

    Installed as a filter rather than via `extra=` on every log call, so records
    from third-party libraries don't make the formatter fail with a KeyError.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        record.account = getattr(record, "account", current_account.get())
        return True


def setup_logging(
    account: str = DEFAULT_ACCOUNT_LABEL, *, level: int = logging.INFO
) -> None:
    """Install a clean console handler plus a verbose file handler.

    The console shows INFO and above in `[time] [account] message` form; FEN
    and engine picks are logged at DEBUG and only land in `DEBUG_LOG_FILE`.
    """
    current_account.set(account)

    console = logging.StreamHandler()
    console.setLevel(level)
    console.setFormatter(logging.Formatter(LOG_FORMAT, datefmt=LOG_TIME_FORMAT))
    console.addFilter(AccountFilter())

    file_handler = RotatingFileHandler(
        os.environ.get("CHESS_LOG_FILE") or DEBUG_LOG_FILE,
        maxBytes=LOG_FILE_MAX_BYTES,
        backupCount=LOG_FILE_BACKUPS,
        encoding="utf-8",
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(
        logging.Formatter(LOG_FILE_FORMAT, datefmt=LOG_FILE_TIME_FORMAT)
    )
    file_handler.addFilter(AccountFilter())

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(console)
    root.addHandler(file_handler)
    # The root logger must pass DEBUG so the file handler sees it; the console
    # handler filters it back down to INFO.
    root.setLevel(logging.DEBUG)

    for name in NOISY_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


class UrkoError(RuntimeError):
    """api.urko.io replied with something other than `status: ok`, or the response was unreadable."""


class UrkoTransientError(UrkoError):
    """A gateway/network failure worth retrying.

    Observed example: HTTP 502 with an HTML body from /v1/game/mover. This is
    separated from `UrkoError` because the handling differs — idempotent
    endpoints can simply be retried, while `mover` must first be reconciled via
    `estado` because the move may already have been recorded by the server.
    """


class EngineError(RuntimeError):
    """chess-api.com returned no move after all attempts."""


class EngineMissError(EngineError):
    """A database provider doesn't have this position cached (404 / nobestmove).

    This is expected, not a failure — the round-robin logs it at DEBUG and
    silently moves on to the next provider, so the terminal isn't spammed with
    harmless cache misses.
    """


def _describe(err: BaseException) -> str:
    """Exception class name + message, for logs that can be diagnosed.

    `str()` of `httpx.ConnectTimeout`, `ReadTimeout`, `PoolTimeout`, and
    `ConnectError` without an errno is the empty string, so a log that only uses
    `{err}` carries no information at all. The `__cause__` chain is also walked
    because httpx wraps httpcore exceptions.
    """
    parts: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = err
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        message = str(current)
        parts.append(
            f"{type(current).__name__}: {message}"
            if message
            else type(current).__name__
        )
        current = current.__cause__
    return " <- ".join(parts)


def build_http_client(
    *, force_ipv4: bool = FORCE_IPV4, proxy: str | None = None
) -> httpx.AsyncClient:
    """httpx client for one account.

    When `force_ipv4`, the socket is pinned to AF_INET so the NAT64 addresses
    some local resolvers return aren't tried first, and the transport gets its
    own connect retry (transport-level retry only applies to connection-open
    failures, so it is safe for non-idempotent POSTs).

    `proxy` accepts the forms httpx understands (`http://`, `https://`,
    `socks5://`, with optional credentials). Note: when a proxy is used, httpx
    swaps the pool for AsyncHTTPProxy/AsyncSOCKSProxy which IGNORES
    `local_address` and `retries` — so the IPv4 pin does not apply on the proxy
    path. That's fine because DNS resolution and address selection are done by
    the proxy, not by this host.
    """
    transport = httpx.AsyncHTTPTransport(
        retries=CONNECT_RETRIES,
        local_address="0.0.0.0" if force_ipv4 and proxy is None else None,
        proxy=proxy,
    )
    return httpx.AsyncClient(transport=transport)


# ---- Configuration from files ----
def _read_lines(path: str | Path) -> list[str]:
    """Non-empty lines from a file, without `#` comments.

    A missing file is treated as an empty list: `proxies.txt` is optional, and a
    missing `data.txt` is reported by the caller with a more useful message than
    FileNotFoundError.
    """
    file = Path(path)
    if not file.is_file():
        return []
    lines: list[str] = []
    for raw in file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            lines.append(line)
    return lines


def load_accounts(path: str | Path = ACCOUNTS_FILE) -> list[str]:
    """initData for each account, one per line."""
    return _read_lines(path)


def load_proxies(path: str | Path = PROXIES_FILE) -> list[str]:
    """List of proxies, one per line. Empty means every account connects directly."""
    return _read_lines(path)


def select_proxy(proxies: Sequence[str], index: int) -> str | None:
    """Proxy for the `index`-th account, cycling when proxies are fewer than accounts."""
    if not proxies:
        return None
    return proxies[index % len(proxies)]


def _env_int(name: str, default: int) -> int:
    """Integer from the environment, falling back to `default` when unreadable."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        log.warning("%s=%r is not a number, using %s", name, raw, default)
        return default


def _env_bool(name: str, default: bool) -> bool:
    """Boolean from the environment, falling back to `default` when unreadable."""
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on", "y"):
        return True
    if raw in ("0", "false", "no", "off", "n"):
        return False
    log.warning("%s=%r is not a boolean, using %s", name, raw, default)
    return default


@dataclass(frozen=True, slots=True)
class Settings:
    """Configuration from .env.

    `bet` is the single bet nominal used for every game.
    `plays_per_account == UNLIMITED_PLAYS` (0) means the account keeps playing
    until gold is no longer enough to cover the bet. `workers` caps how many
    accounts run
    concurrently (1 = sequential). `stockfish_local` prefers a local Stockfish
    binary (falling back to the online engines when it's missing or fails);
    `stockfish_path` overrides the binary search.
    """

    bet: int
    plays_per_account: int
    workers: int = DEFAULT_WORKERS
    stockfish_local: bool = False
    stockfish_path: str = ""

    def __init__(
        self,
        bet: int,
        plays_per_account: int,
        workers: int = DEFAULT_WORKERS,
        stockfish_local: bool = False,
        stockfish_path: str = "",
    ) -> None:
        object.__setattr__(self, "bet", int(bet))
        object.__setattr__(self, "plays_per_account", plays_per_account)
        object.__setattr__(self, "workers", max(1, workers))
        object.__setattr__(self, "stockfish_local", stockfish_local)
        object.__setattr__(self, "stockfish_path", stockfish_path)

    @property
    def unlimited(self) -> bool:
        return self.plays_per_account == UNLIMITED_PLAYS

    @classmethod
    def from_env(cls) -> Settings:
        return cls(
            bet=_env_int("BET", DEFAULT_BET),
            plays_per_account=_env_int("PLAY_PER_ACCOUNT", DEFAULT_PLAYS_PER_ACCOUNT),
            workers=_env_int("WORKERS", DEFAULT_WORKERS),
            stockfish_local=_env_bool("STOCKFISH_LOCAL", False),
            stockfish_path=os.environ.get("STOCKFISH_PATH", "").strip(),
        )


# ---- initData ----
def telegram_user_id(init_data: str) -> int | None:
    """Extract the Telegram user id from the launch-params string.

    Needed to read `fin.ganadorUserId` from /v1/game/estado, because that
    endpoint does not send `ganador` (b/n) the way /v1/game/mover does.
    """
    raw_user = parse_qs(init_data).get("user", [""])[0]
    if not raw_user:
        return None
    try:
        user = json.loads(unquote(raw_user))
    except ValueError:
        return None
    user_id = user.get("id") if isinstance(user, dict) else None
    return user_id if isinstance(user_id, int) else None


# ---- Board ----
def _fen_rank(rank: str) -> str:
    parts: list[str] = []
    for ch, group in groupby(rank):
        if ch == ".":
            parts.append(str(sum(1 for _ in group)))
        else:
            parts.extend(group)
    return "".join(parts)


@dataclass(frozen=True, slots=True)
class Board:
    """Contents of `estado.payload.tablero`.

    `squares` is 64 characters, rank 8 -> rank 1, dot = empty square.
    `ply` increases monotonically and is used to detect a new move.
    """

    squares: str
    turn: str
    castling: str
    ep_square: int
    ply: int
    half_move_clock: int

    @property
    def white_to_move(self) -> bool:
        return self.turn == WINNER_WHITE

    def to_fen(self) -> str:
        rows = [_fen_rank(self.squares[i * 8 : (i + 1) * 8]) for i in range(8)]
        ep = "-"
        if 0 <= self.ep_square < 64:
            ep = FILE_NAMES[self.ep_square % 8] + str(8 - self.ep_square // 8)
        active = "w" if self.white_to_move else "b"
        return (
            f"{'/'.join(rows)} {active} {self.castling or '-'} {ep} "
            f"{self.half_move_clock} {self.ply // 2 + 1}"
        )

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> Board:
        squares = payload.get("t")
        if not isinstance(squares, str) or len(squares) != 64:
            raise UrkoError(f"tablero.t must be 64 characters, got {squares!r}")
        return cls(
            squares=squares,
            turn=str(payload.get("turno") or WINNER_WHITE),
            castling=str(payload.get("enr") or ""),
            ep_square=int(payload.get("ap", -1) or -1),
            ply=int(payload.get("ply") or 0),
            half_move_clock=int(payload.get("sc") or 0),
        )


# ---- End result ----
@dataclass(frozen=True, slots=True)
class Finish:
    """The `fin` object, unifying the shapes from `mover` and from `estado`."""

    reason: str | None
    prize: int
    winner_side: str | None = None
    winner_user_id: int | None = None
    gold: int | None = None

    def outcome(self, seat: int, our_user_id: int | None) -> str:
        """Result from our point of view.

        `winner_side` only appears in the mover response, `winner_user_id` only
        in the estado response. When both are empty, the game is a draw. When
        only `winner_user_id` is present but `our_user_id` is unknown, the result
        cannot be determined.
        """
        if self.winner_side in (WINNER_WHITE, WINNER_BLACK):
            we_are_white = seat == SEAT_WHITE
            return (
                OUTCOME_WIN
                if (self.winner_side == WINNER_WHITE) == we_are_white
                else OUTCOME_LOSS
            )
        if self.winner_user_id is not None:
            if our_user_id is None:
                return OUTCOME_UNKNOWN
            return OUTCOME_WIN if self.winner_user_id == our_user_id else OUTCOME_LOSS
        return OUTCOME_DRAW

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> Finish:
        winner_id = payload.get("ganadorUserId")
        return cls(
            reason=payload.get("motivo"),
            prize=int(payload.get("premio") or 0),
            winner_side=payload.get("ganador"),
            winner_user_id=winner_id if isinstance(winner_id, int) else None,
            gold=payload.get("gold"),
        )


@dataclass(frozen=True, slots=True)
class GameState:
    """Payload of /v1/game/estado.

    When `estado == "buscando"`, `board` is None and `legal_moves` is empty.
    """

    game_id: int
    state: str
    turn: int | None
    our_seat: int
    our_gold: int | None
    opponent: str | None
    opponent_is_bot: bool
    legal_moves: tuple[str, ...]
    ms_left: int | None
    board: Board | None
    finish: Finish | None

    @property
    def playing(self) -> bool:
        return self.state == STATE_PLAYING

    @property
    def searching(self) -> bool:
        return self.state == STATE_SEARCHING

    @property
    def finished(self) -> bool:
        return self.state == STATE_FINISHED or self.finish is not None

    @property
    def our_turn(self) -> bool:
        return self.playing and self.turn == self.our_seat

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any], our_seat: int) -> GameState:
        board = payload.get("tablero")
        finish = payload.get("fin")
        seat = payload.get("miAsiento")
        opponent = next(
            (
                p
                for p in payload.get("jugadores") or []
                if isinstance(p, Mapping) and p.get("asiento") != our_seat
            ),
            {},
        )
        return cls(
            game_id=int(payload.get("id") or 0),
            state=str(payload.get("estado") or ""),
            turn=payload.get("turno"),
            our_seat=int(seat if seat is not None else our_seat),
            our_gold=payload.get("miGold"),
            opponent=opponent.get("nombre"),
            opponent_is_bot=bool(opponent.get("esBot")),
            legal_moves=tuple(payload.get("legales") or ()),
            ms_left=payload.get("msQueda"),
            board=Board.from_payload(board) if isinstance(board, dict) else None,
            finish=Finish.from_payload(finish) if isinstance(finish, dict) else None,
        )


@dataclass(frozen=True, slots=True)
class MoveResult:
    """Payload of /v1/game/mover. `tablero` is always null, so it isn't parsed."""

    accepted: bool
    turn: int | None
    game_state: str | None
    captured: bool
    promoted: bool
    check: bool
    finish: Finish | None

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> MoveResult:
        events = payload.get("eventos") or {}
        finish = payload.get("fin")
        return cls(
            accepted=bool(payload.get("ok")),
            turn=payload.get("turno"),
            game_state=payload.get("estadoP"),
            captured=bool(events.get("come")),
            promoted=bool(events.get("corona")),
            check=bool(events.get("jaque")),
            finish=Finish.from_payload(finish) if isinstance(finish, dict) else None,
        )


@dataclass(frozen=True, slots=True)
class JoinedGame:
    """Payload of /v1/game/entrar. `gold` already has the bet deducted."""

    game_id: int
    seat: int
    bet: int
    gold: int

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> JoinedGame:
        game_id = payload.get("partidaId")
        if not isinstance(game_id, int):
            raise UrkoError(f"entrar response has no partidaId: {payload}")
        return cls(
            game_id=game_id,
            seat=int(payload.get("asiento") or 0),
            bet=int(payload.get("apuesta") or 0),
            gold=int(payload.get("gold") or 0),
        )


@dataclass(frozen=True, slots=True)
class GameOutcome:
    """Summary of one finished game."""

    game_id: int
    outcome: str
    reason: str | None
    prize: int
    our_moves: int
    gold: int | None


# ---- Client ----
class UrkoGameClient:
    """The /v1/game/* endpoints for one account."""

    def __init__(
        self, http: httpx.AsyncClient, init_data: str, *, base_url: str = API_BASE
    ) -> None:
        self._http = http
        self._base_url = base_url
        self.user_id = telegram_user_id(init_data)
        self._headers = {
            "Content-Type": "application/json",
            "launch-params": init_data,
            "User-Agent": USER_AGENT,
            "Origin": GAME_ORIGIN,
            "Referer": GAME_ORIGIN + "/",
            "Accept": "*/*",
        }

    async def _post_once(self, path: str, payload: dict[str, Any] | None = None) -> Any:
        """POST once and return the `payload` contents.

        Raise `UrkoTransientError` for network failures and for gateway
        responses worth retrying (5xx/429/408, including HTML bodies like
        `<html>bad gateway</html>` that fail to parse as JSON), and `UrkoError`
        for responses whose error is permanent (400/403, `status: error`, payload
        not an object).
        """
        try:
            resp = await self._http.post(
                self._base_url + path,
                json=payload or {},
                headers=self._headers,
                timeout=API_TIMEOUT,
            )
        except httpx.HTTPError as err:
            raise UrkoTransientError(f"{path}: {_describe(err)}") from err

        retryable = resp.status_code in API_RETRY_STATUS
        try:
            body = resp.json()
        except ValueError as err:
            message = f"{path}: response is not JSON (HTTP {resp.status_code})"
            raise (UrkoTransientError if retryable else UrkoError)(message) from err
        if not isinstance(body, dict):
            message = f"{path}: response is not a JSON object (HTTP {resp.status_code})"
            raise (UrkoTransientError if retryable else UrkoError)(message)
        if body.get("status") != "ok":
            detail = str(body.get("payload") or body.get("message") or body)[:200]
            message = f"{path}: HTTP {resp.status_code}: {detail}"
            raise (UrkoTransientError if retryable else UrkoError)(message)
        data = body.get("payload")
        if not isinstance(data, dict):
            raise UrkoError(f"{path}: payload is not an object: {data!r}")
        return data

    async def _post(
        self, path: str, payload: dict[str, Any] | None = None, *, retries: int = 1
    ) -> Any:
        """POST with retry for transient failures.

        `retries` defaults to 1 (no retry) because /v1/game/entrar and
        /v1/game/mover are not idempotent: retrying `entrar` after a 502 that
        actually succeeded would join a second game and deduct gold twice. Only a
        caller that knows its endpoint is safe to repeat should raise this
        number.
        """
        delay = API_RETRY_DELAY
        attempt = 1
        while True:
            try:
                return await self._post_once(path, payload)
            except UrkoTransientError as err:
                if attempt >= retries:
                    raise
                log.warning(
                    "%s failed, retrying (%d/%d): %s", path, attempt, retries, err
                )
            await asyncio.sleep(delay)
            delay = min(delay * API_RETRY_BACKOFF, API_RETRY_MAX_DELAY)
            attempt += 1

    async def join_game(
        self,
        bet: int,
        *,
        game: str = GAME_CHESS,
        mode: str = MODE_RAPID,
        avatar: str | None = None,
    ) -> JoinedGame:
        """Join the queue for a new game. Gold is deducted by `bet` immediately.

        Two failure classes are retried:

        * "table busy" — the server rejects the join explicitly without
          deducting gold, so it's safe to try again.
        * a transient gateway failure (timeout/502) — `mias` is checked
          first: when its `partidas` lists a live game, the timed-out join
          actually landed and that game is adopted and played; when it
          doesn't, the join is resent. (Note: `mias.playing` is the lobby's
          online-player count, not an active-game flag.)
        """
        body: dict[str, Any] = {"juego": game, "modo": mode, "apuesta": bet}
        if avatar is not None:
            body["avatar"] = avatar
        busy_delay = JOIN_TABLE_BUSY_DELAY
        transient_delay = API_RETRY_DELAY
        busy_attempt = 0
        transient_attempt = 0
        while True:
            try:
                return JoinedGame.from_payload(
                    await self._post("/v1/game/entrar", body)
                )
            except UrkoTransientError as err:
                transient_attempt += 1
                if transient_attempt >= JOIN_TRANSIENT_ATTEMPTS:
                    raise
                adopted = await self._adopt_live_game(bet)
                if adopted is not None:
                    log.info(
                        "join failed but mias shows live game %s — adopting it",
                        adopted.game_id,
                    )
                    return adopted
                log.warning(
                    "join failed (%d/%d): %s | no live game per mias, "
                    "retrying in %.0fs",
                    transient_attempt,
                    JOIN_TRANSIENT_ATTEMPTS,
                    err,
                    transient_delay,
                )
                await asyncio.sleep(transient_delay)
                transient_delay = min(
                    transient_delay * API_RETRY_BACKOFF, API_RETRY_MAX_DELAY
                )
            except UrkoError as err:
                if "table busy" not in str(err):
                    raise
                busy_attempt += 1
                if busy_attempt >= JOIN_TABLE_BUSY_ATTEMPTS:
                    raise
                log.warning(
                    "table busy (%d/%d), retrying in %.0fs",
                    busy_attempt,
                    JOIN_TABLE_BUSY_ATTEMPTS,
                    busy_delay,
                )
                await asyncio.sleep(busy_delay)

    async def _adopt_live_game(self, bet: int) -> JoinedGame | None:
        """Resume the live game `mias` reports, or None when there is none.

        After a timed-out `entrar` the join may already have landed; this is
        the same recovery the official client performs (its `verMias()`):
        `mias.partidas` lists live games — each item carries at least
        `partidaId` and `miTurno` — and the one where it's our turn is
        preferred. Our seat comes from `estado`'s `miAsiento`, so it can't be
        guessed wrong. When `partidas` is empty the join did not land and the
        caller may safely resend `entrar`.

        `mias.playing` is deliberately ignored: it is the lobby's online
        player count, not an active-game flag. When mias itself is
        unreachable, None is returned so the resend happens anyway —
        persistence is preferred over a rare double join.
        """
        try:
            payload = await self._post("/v1/game/mias", retries=2)
        except UrkoError as err:
            log.warning("could not verify via mias, assuming no live game: %s", err)
            return None
        partidas = payload.get("partidas")
        if not isinstance(partidas, list):
            return None
        viva = next(
            (p for p in partidas if isinstance(p, Mapping) and p.get("miTurno")),
            None,
        ) or next((p for p in partidas if isinstance(p, Mapping)), None)
        game_id = viva.get("partidaId") if viva else None
        if not isinstance(game_id, int):
            return None
        state = await self.fetch_state(game_id, 0)
        gold = payload.get("gold")
        return JoinedGame(
            game_id=game_id,
            seat=state.our_seat,
            bet=int(viva.get("apuesta") or bet),
            gold=gold if isinstance(gold, int) else 0,
        )

    async def fetch_state(self, game_id: int, our_seat: int) -> GameState:
        """Read the current board. Idempotent, so safe to retry on a gateway 502."""
        payload = await self._post(
            "/v1/game/estado", {"partidaId": game_id}, retries=API_RETRIES
        )
        return GameState.from_payload(payload, our_seat)

    async def fetch_gold(self) -> int | None:
        """Current gold balance, or None if the server doesn't send it.

        Needed for PLAY_PER_ACCOUNT=0 mode: before joining the next game the
        balance must be checked because `entrar` will reject (or deduct from an
        insufficient balance) once gold drops below the bet. This endpoint is
        read-only, so safe to retry on a gateway 502.
        """
        payload = await self._post("/v1/game/mias", retries=API_RETRIES)
        gold = payload.get("gold")
        return gold if isinstance(gold, int) else None

    async def send_move(self, game_id: int, uci: str) -> MoveResult:
        """Send one move. NOT idempotent: don't retry without checking estado."""
        payload = await self._post(
            "/v1/game/mover", {"partidaId": game_id, "jugada": uci}
        )
        return MoveResult.from_payload(payload)


def fen_without_ep(fen: str) -> str:
    """The same FEN with the en passant field cleared.

    chess-api.com rejects every FEN whose en passant field is set, including
    positions that are legal and accepted by python-chess: the standard FEN after
    e2e4 (`... b KQkq e3 0 1`) is answered with INVALID_FEN_VALIDATION_ERROR,
    while the same FEN with `-` is evaluated normally. Because every two-square
    pawn push fills that field, without this adjustment the engine fails on
    almost every second move.

    The only side effect is that one possible en passant capture drops out of the
    engine's consideration; the server's `legales` list remains the authority.
    """
    parts = fen.split(" ")
    if len(parts) == 6 and parts[3] != "-":
        parts[3] = "-"
        return " ".join(parts)
    return fen


def _sanitize_proxy(proxy: str) -> str:
    """Proxy URL without credentials, for logging purposes."""
    if "://" not in proxy:
        return proxy
    scheme, rest = proxy.split("://", 1)
    if "@" in rest:
        rest = rest.rsplit("@", 1)[1]
    return f"{scheme}://{rest}"


class ProxyPool:
    """Random proxy rotation for engine calls.

    One engine call = one random proxy, without repeating the same proxy twice
    in a row, so consecutive requests leave from different IPs and per-IP rate
    limits (chess-api.com, for example) are less likely to trip. A proxy that
    fails at the network level gets a short cooldown instead of being hammered.
    """

    PROXY_COOLDOWN: Final = 60.0

    def __init__(self, proxies: Sequence[str]) -> None:
        self._proxies = [p for p in proxies if p.strip()]
        self._rng = random.Random()
        self._last: str | None = None
        self._dead_until: dict[str, float] = {}

    @property
    def empty(self) -> bool:
        return not self._proxies

    def pick(self) -> str | None:
        """Next random proxy, or None when there are no proxies at all."""
        if not self._proxies:
            return None
        now = time.monotonic()
        alive = [p for p in self._proxies if self._dead_until.get(p, 0.0) <= now]
        if not alive:
            # All proxies are cooling down; pick one anyway so the bot keeps going.
            alive = self._proxies
        if len(alive) == 1:
            chosen = alive[0]
        else:
            candidates = [p for p in alive if p != self._last]
            chosen = self._rng.choice(candidates or alive)
        self._last = chosen
        return chosen

    def mark_failed(self, proxy: str) -> None:
        """Mark a proxy dead; `pick()` skips it for the cooldown period."""
        self._dead_until[proxy] = time.monotonic() + self.PROXY_COOLDOWN

    def sanitized(self, proxy: str) -> str:
        return _sanitize_proxy(proxy)


class _ProxyMixin:
    """Engine HTTP requests through a random proxy when `proxy_pool` is set.

    Every attempt uses one proxy from the pool so the exit IP changes each move;
    a network-level failure marks that proxy dead and the next attempt
    automatically picks another one.
    """

    _http: httpx.AsyncClient
    _pool: ProxyPool | None

    async def _request(
        self, method: str, url: str, **kwargs: Any
    ) -> tuple[httpx.Response, str | None]:
        """One HTTP request; returns `(response, proxy)` with proxy=None when
        the request goes direct (no proxy)."""
        if self._pool is None or self._pool.empty:
            return await self._http.request(method, url, **kwargs), None
        proxy = self._pool.pick()
        assert proxy is not None
        client = build_http_client(proxy=proxy)
        try:
            return await client.request(method, url, **kwargs), proxy
        except httpx.ProxyError:
            self._pool.mark_failed(proxy)
            raise
        except httpx.ConnectError:
            self._pool.mark_failed(proxy)
            raise
        finally:
            await client.aclose()

    def _proxy_suffix(self, proxy: str | None) -> str:
        """Log suffix `via proxy host:port` — credentials are not printed."""
        if not proxy:
            return ""
        return f" via proxy {_sanitize_proxy(proxy)}"


class ChessApiEngine(_ProxyMixin):
    """Best move from chess-api.com (Stockfish NNUE), with retries."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        url: str = ENGINE_URL,
        depth: int = ENGINE_DEPTH,
        retries: int = ENGINE_RETRIES,
        proxy_pool: ProxyPool | None = None,
    ) -> None:
        self._http = http
        self._url = url
        self._depth = depth
        self._retries = retries
        self._pool = proxy_pool

    async def best_move(self, fen: str) -> str:
        """Return the best UCI move for `fen`.

        Raise `EngineError` if every attempt fails. The delay between attempts
        grows exponentially: observed failures are transient (ConnectTimeout),
        and retries spaced a fixed 1s apart tend to land in the same outage
        window.

        FEN rejection is the exception: it's deterministic, so the FEN is retried
        once without the en passant square and, if still rejected, attempts stop
        rather than sending an identical request until the retry quota runs out.
        """
        attempt_fen = fen
        delay = ENGINE_RETRY_DELAY
        for attempt in range(1, self._retries + 1):
            body = {
                "fen": attempt_fen,
                "depth": self._depth,
                "maxThinkingTime": ENGINE_MAX_THINKING_MS,
                "variants": 1,
            }
            fen_rejected = False
            proxy: str | None = None
            try:
                resp, proxy = await self._request(
                    "POST",
                    self._url,
                    json=body,
                    headers={"Content-Type": "application/json"},
                    timeout=ENGINE_TIMEOUT,
                )
                data = resp.json()
            except httpx.HTTPError as err:
                # The timeout/connect family has an empty str(), so the class
                # name must be logged too, to tell the causes apart.
                detail = f"network: {_describe(err)}{self._proxy_suffix(proxy)}"
            except ValueError as err:
                detail = "response is not JSON"
            else:
                move = data.get("move") if isinstance(data, dict) else None
                if isinstance(move, str) and move:
                    log.debug(
                        "engine picked %s (depth %s, eval %s)%s",
                        move,
                        data.get("depth"),
                        data.get("eval"),
                        self._proxy_suffix(proxy),
                    )
                    return move
                if isinstance(data, dict):
                    fen_rejected = str(data.get("error") or "").startswith(
                        "INVALID_FEN"
                    )
                detail = f"HTTP {resp.status_code}: {str(data)[:200]}"
            log.warning("engine failed (%d/%d): %s", attempt, self._retries, detail)
            if fen_rejected:
                relaxed = fen_without_ep(attempt_fen)
                if relaxed == attempt_fen:
                    break
                log.warning("FEN rejected, retrying without en passant square")
                attempt_fen = relaxed
                continue
            if attempt < self._retries:
                await asyncio.sleep(delay)
                delay = min(delay * ENGINE_RETRY_BACKOFF, ENGINE_RETRY_MAX_DELAY)
        raise EngineError("no move returned for FEN")


# 4-5 char UCI: from-square to-square plus optional promotion piece.
_UCI_MOVE_RE: Final = re.compile(r"^[a-h][1-8][a-h][1-8][qrbn]?$")


def _parse_bestmove(raw: Any) -> str | None:
    """Extract the UCI move from a `bestmove` field like "bestmove e2e4 ponder e7e5".

    Rejects junk such as "(none)", which stockfish.online returns when the
    position has no legal moves (checkmate/stalemate), instead of a real move.
    """
    if not isinstance(raw, str):
        return None
    parts = raw.split()
    if len(parts) >= 2 and parts[0] == "bestmove":
        move = parts[1]
        if _UCI_MOVE_RE.match(move):
            return move
    return None


class StockfishOnlineEngine(_ProxyMixin):
    """Best move from stockfish.online (Stockfish 17.1), with retries.

    Unlike chess-api.com this provider accepts FENs with an en passant square,
    so no `fen_without_ep` workaround is needed here.
    """

    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        url: str = STOCKFISH_ONLINE_URL,
        depth: int = ENGINE_DEPTH,
        retries: int = ENGINE_RETRIES,
        proxy_pool: ProxyPool | None = None,
    ) -> None:
        self._http = http
        self._url = url
        self._depth = depth
        self._retries = retries
        self._pool = proxy_pool

    async def best_move(self, fen: str) -> str:
        """Return the best UCI move for `fen`.

        Raise `EngineError` if every attempt fails. The response is
        `{"success": true, "bestmove": "bestmove e2e4 ponder e7e5", ...}`; a
        `success: false` body (e.g. "Invalid FEN" or a quota error) is treated
        as a failure and retried like a network error.
        """
        delay = ENGINE_RETRY_DELAY
        for attempt in range(1, self._retries + 1):
            proxy: str | None = None
            try:
                resp, proxy = await self._request(
                    "GET",
                    self._url,
                    params={"fen": fen, "depth": self._depth},
                    timeout=ENGINE_TIMEOUT,
                )
                data = resp.json()
            except httpx.HTTPError as err:
                detail = f"network: {_describe(err)}{self._proxy_suffix(proxy)}"
            except ValueError as err:
                detail = "response is not JSON"
            else:
                if isinstance(data, dict) and data.get("success"):
                    move = _parse_bestmove(data.get("bestmove"))
                    if move:
                        log.debug(
                            "engine picked %s (depth %s, eval %s)%s",
                            move,
                            self._depth,
                            data.get("evaluation"),
                            self._proxy_suffix(proxy),
                        )
                        return move
                    detail = f"no bestmove in response: {str(data)[:200]}"
                else:
                    detail = f"HTTP {resp.status_code}: {str(data)[:200]}"
            log.warning("engine failed (%d/%d): %s", attempt, self._retries, detail)
            if attempt < self._retries:
                await asyncio.sleep(delay)
                delay = min(delay * ENGINE_RETRY_BACKOFF, ENGINE_RETRY_MAX_DELAY)
        raise EngineError("no move returned for FEN")


class LichessCloudEngine(_ProxyMixin):
    """Best move from Lichess's free cloud evaluation.

    No API key needed, but only positions that Lichess users have analyzed are
    served; anything else returns HTTP 404, which the round-robin treats as a
    failover to the next provider.
    """

    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        url: str = LICHESS_CLOUD_EVAL_URL,
        retries: int = ENGINE_RETRIES,
        proxy_pool: ProxyPool | None = None,
    ) -> None:
        self._http = http
        self._url = url
        self._retries = retries
        self._pool = proxy_pool

    async def best_move(self, fen: str) -> str:
        """Return the best UCI move for `fen`.

        Raise `EngineError` if every attempt fails. A 404 means the position
        isn't in Lichess's cache, which is deterministic — retrying won't help,
        so it fails immediately and the round-robin moves on.
        """
        delay = ENGINE_RETRY_DELAY
        for attempt in range(1, self._retries + 1):
            proxy: str | None = None
            try:
                resp, proxy = await self._request(
                    "GET",
                    self._url,
                    params={"fen": fen, "multiPv": 1},
                    timeout=ENGINE_TIMEOUT,
                )
                data = resp.json()
            except httpx.HTTPError as err:
                detail = f"network: {_describe(err)}{self._proxy_suffix(proxy)}"
            except ValueError as err:
                detail = "response is not JSON"
            else:
                if resp.status_code == 404:
                    detail = f"HTTP 404: {str(data)[:200]}"
                    log.debug(
                        "engine failed (%d/%d): %s", attempt, self._retries, detail
                    )
                    raise EngineMissError("no move returned for FEN")
                if isinstance(data, dict):
                    pvs = data.get("pvs")
                    if isinstance(pvs, list) and pvs:
                        moves = pvs[0].get("moves")
                        if isinstance(moves, str) and moves:
                            move = moves.split()[0]
                            log.debug(
                                "engine picked %s (depth %s, eval %s)%s",
                                move,
                                data.get("depth"),
                                pvs[0].get("cp"),
                                self._proxy_suffix(proxy),
                            )
                            return move
                    detail = f"no pvs in response: {str(data)[:200]}"
                else:
                    detail = f"HTTP {resp.status_code}: {str(data)[:200]}"
            log.warning("engine failed (%d/%d): %s", attempt, self._retries, detail)
            if attempt < self._retries:
                await asyncio.sleep(delay)
                delay = min(delay * ENGINE_RETRY_BACKOFF, ENGINE_RETRY_MAX_DELAY)
        raise EngineError("no move returned for FEN")


class ChessDbEngine(_ProxyMixin):
    """Best move from chessdb.cn's opening/analysis database.

    Free, no API key. Like Lichess Cloud Eval it only covers positions that
    have already been analyzed; anything else replies
    `{"status":"nobestmove"}` (or "invalid board" for a bad FEN), which is
    deterministic — retrying won't help, so it fails immediately and the
    round-robin moves on.
    """

    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        url: str = CHESSDB_URL,
        retries: int = ENGINE_RETRIES,
        proxy_pool: ProxyPool | None = None,
    ) -> None:
        self._http = http
        self._url = url
        self._retries = retries
        self._pool = proxy_pool

    async def best_move(self, fen: str) -> str:
        """Return the best UCI move for `fen`.

        Raise `EngineError` if every attempt fails. `{"status":"nobestmove"}`
        means the position isn't in the database and is treated as an immediate
        failure so the round-robin moves on.
        """
        delay = ENGINE_RETRY_DELAY
        for attempt in range(1, self._retries + 1):
            proxy: str | None = None
            try:
                resp, proxy = await self._request(
                    "GET",
                    self._url,
                    params={"action": "query", "board": fen, "json": "1"},
                    timeout=ENGINE_TIMEOUT,
                )
                data = resp.json()
            except httpx.HTTPError as err:
                detail = f"network: {_describe(err)}{self._proxy_suffix(proxy)}"
            except ValueError as err:
                detail = "response is not JSON"
            else:
                if isinstance(data, dict) and data.get("status") == "ok":
                    move = data.get("move")
                    if not (isinstance(move, str) and _UCI_MOVE_RE.match(move)):
                        # Endgame/tablebase positions come back as search_moves
                        # instead of a single "move"; the first one is the top.
                        search = data.get("search_moves")
                        if isinstance(search, list) and search:
                            first = search[0]
                            if isinstance(first, dict):
                                move = first.get("uci")
                    if isinstance(move, str) and _UCI_MOVE_RE.match(move):
                        log.debug("engine picked %s%s", move, self._proxy_suffix(proxy))
                        return move
                    detail = "no move in response"
                else:
                    # "nobestmove" / "invalid board": deterministic, fail fast.
                    detail = f"HTTP {resp.status_code}: {str(data)[:200]}"
                    log.debug(
                        "engine failed (%d/%d): %s", attempt, self._retries, detail
                    )
                    raise EngineMissError("no move returned for FEN")
            log.warning("engine failed (%d/%d): %s", attempt, self._retries, detail)
            if attempt < self._retries:
                await asyncio.sleep(delay)
                delay = min(delay * ENGINE_RETRY_BACKOFF, ENGINE_RETRY_MAX_DELAY)
        raise EngineError("no move returned for FEN")


class RoundRobinEngine:
    """Distribute best_move calls across several providers.

    The provider index rotates on every call, so no single provider eats the
    whole session's quota (the reason chess-api.com hit its daily limit). When a
    provider raises `EngineError` — e.g. a rate limit — the next provider is
    tried immediately instead of failing the move.

    That provider is also benched for `ENGINE_PROVIDER_COOLDOWN` (circuit
    breaker): while benched it isn't consulted at all, so a dead provider
    doesn't burn part of every move's failover budget. A cache miss
    (`EngineMissError`) is expected and never benches. When every provider is
    benched, they are all tried anyway — a slow attempt still beats failing
    the move.
    """

    def __init__(
        self, providers: Sequence[ChessApiEngine | StockfishOnlineEngine]
    ) -> None:
        if not providers:
            raise ValueError("round-robin needs at least one engine provider")
        self._providers = list(providers)
        self._index = 0
        self._dead_until: dict[int, float] = {}

    def _candidates(self) -> list[int]:
        """Rotation order from the current index, with benched providers skipped."""
        order = [
            (self._index + k) % len(self._providers)
            for k in range(len(self._providers))
        ]
        now = time.monotonic()
        alive = [i for i in order if self._dead_until.get(i, 0.0) <= now]
        # Everyone is benched; try them all rather than failing the move.
        return alive or order

    async def best_move(self, fen: str) -> str:
        errors: list[str] = []
        for index in self._candidates():
            provider = self._providers[index]
            self._index = (index + 1) % len(self._providers)
            try:
                return await provider.best_move(fen)
            except EngineMissError as err:
                # Expected cache miss — log to the file only, keep the terminal
                # quiet and just move on to the next provider.
                errors.append(f"{type(provider).__name__}: {err}")
                log.debug(
                    "engine %s has no move cached, trying next provider: %s",
                    type(provider).__name__,
                    err,
                )
            except EngineError as err:
                errors.append(f"{type(provider).__name__}: {err}")
                self._dead_until[index] = time.monotonic() + ENGINE_PROVIDER_COOLDOWN
                log.warning(
                    "engine %s failed, benched for %.0f min, trying next provider: %s",
                    type(provider).__name__,
                    ENGINE_PROVIDER_COOLDOWN / 60,
                    err,
                )
        raise EngineError("all engines failed: " + "; ".join(errors))


def _find_stockfish(path: str) -> str | None:
    """Resolve a usable local Stockfish binary, or None when not found.

    `path` (STOCKFISH_PATH) wins when the file exists; otherwise the common
    bundled location and then PATH are tried. Returns None so the caller can
    fall back to the online engines.
    """
    if path:
        if os.path.isfile(path):
            return path
        log.warning("STOCKFISH_PATH=%r not found, falling back to online", path)
        return None
    for candidate in LOCAL_STOCKFISH_CANDIDATES:
        if os.path.isfile(candidate):
            return candidate
    return shutil.which("stockfish") or shutil.which("stockfish.exe")


class LocalStockfishEngine:
    """Best move from a local Stockfish binary (no network, no rate limit).

    The binary is spawned per move via python-chess's UCI transport, so there
    is no subprocess to clean up and no state to leak across games.
    """

    def __init__(
        self,
        path: str,
        *,
        depth: int = ENGINE_DEPTH,
        thinking_ms: int = ENGINE_MAX_THINKING_MS,
    ) -> None:
        self._path = path
        self._depth = depth
        self._thinking_ms = thinking_ms

    async def best_move(self, fen: str) -> str:
        board = chess.Board(fen)
        limit = chess.engine.Limit(depth=self._depth, time=self._thinking_ms / 1000.0)

        def _play() -> str | None:
            engine = chess.engine.SimpleEngine.popen_uci(self._path)
            try:
                result = engine.play(board, limit)
                return result.move.uci() if result.move else None
            finally:
                engine.quit()

        try:
            move = await asyncio.to_thread(_play)
        except Exception as err:
            raise EngineError(f"local stockfish failed: {_describe(err)}") from err

        if not move:
            raise EngineError("no move returned for FEN")
        log.debug("engine picked %s (local stockfish)", move)
        return move


class PrimaryFallbackEngine:
    """Try the primary engine first; fall back to the secondary on failure.

    Used to prefer a local Stockfish engine and only reach the online
    round-robin when it fails at runtime (a missing binary is resolved before
    this point and results in online-only).
    """

    def __init__(self, primary: Any, fallback: Any) -> None:
        self._primary = primary
        self._fallback = fallback

    async def best_move(self, fen: str) -> str:
        try:
            return await self._primary.best_move(fen)
        except EngineError as err:
            log.warning("local engine failed, trying online: %s", err)
            return await self._fallback.best_move(fen)


def build_engine(
    http: httpx.AsyncClient,
    *,
    proxies: Sequence[str] = (),
    stockfish_local: bool = False,
    stockfish_path: str = "",
) -> Any:
    """Default engine: round-robin between Lichess, chessdb.cn, chess-api.com, and stockfish.online.

    `proxies` (e.g. the whole proxies.txt list) is shared as one pool across
    all providers: each engine request picks a random proxy so the exit IP
    changes every move and per-IP limits are less likely to trip. Empty means
    engine requests go direct without a proxy.

    With `stockfish_local`, a local Stockfish binary is tried first on every
    move; when the binary can't be found (or fails at runtime) the online
    round-robin is used instead. Each provider gets fewer retries so a
    rate-limited one is replaced by the next quickly.
    """
    pool = ProxyPool(proxies)
    online = RoundRobinEngine(
        [
            LichessCloudEngine(
                http, proxy_pool=pool, retries=ENGINE_ROUNDROBIN_RETRIES
            ),
            ChessDbEngine(http, proxy_pool=pool, retries=ENGINE_ROUNDROBIN_RETRIES),
            ChessApiEngine(http, proxy_pool=pool, retries=ENGINE_ROUNDROBIN_RETRIES),
            StockfishOnlineEngine(
                http, proxy_pool=pool, retries=ENGINE_ROUNDROBIN_RETRIES
            ),
        ]
    )
    if stockfish_local:
        path = _find_stockfish(stockfish_path)
        if path is None:
            log.warning("local Stockfish not found, falling back to online engines")
            return online
        log.info("using local Stockfish at %s", path)
        return PrimaryFallbackEngine(LocalStockfishEngine(path), online)
    return online


# ---- Move selection ----
def choose_move(engine_move: str, legal_moves: Sequence[str]) -> str:
    """Reconcile the engine's move with the server's `legales` list.

    The server's list is the authority. Promotion notation isn't verified from
    the HAR recording (the engine gives 'b7b8q', the server may write 'b7b8'), so
    variants with/without the promotion suffix are also tried before giving up
    and falling back to the first legal move.
    """
    if not legal_moves:
        raise UrkoError("server sent no legal moves")
    if engine_move in legal_moves:
        return engine_move
    variants = []
    if len(engine_move) == 5:
        variants.append(engine_move[:4])
    elif len(engine_move) == 4:
        variants.extend(engine_move + suffix for suffix in "qrbn")
    for variant in variants:
        if variant in legal_moves:
            log.warning("%s not accepted, using variant %s", engine_move, variant)
            return variant
    fallback = legal_moves[0]
    log.warning("%s is not legal per server, falling back to %s", engine_move, fallback)
    return fallback


# ---- Waiting ----
async def wait_until_playing(
    client: UrkoGameClient,
    game_id: int,
    our_seat: int,
    *,
    timeout: float = JOIN_WAIT_TIMEOUT,
) -> GameState:
    """Poll until an opponent joins and the board is available.

    Raise `TimeoutError` if no opponent shows up before the deadline.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        state = await client.fetch_state(game_id, our_seat)
        if state.finished or (state.playing and state.board is not None):
            return state
        if loop.time() >= deadline:
            raise TimeoutError(
                f"no opponent joined within {timeout:.0f}s (game {game_id})"
            )
        log.info("waiting for an opponent... (state=%s)", state.state)
        await asyncio.sleep(SEARCH_POLL_DELAY)


async def wait_for_our_turn(
    client: UrkoGameClient,
    game_id: int,
    our_seat: int,
    ply_before: float | None,
    *,
    timeout: float = TURN_WAIT_TIMEOUT,
) -> GameState:
    """Poll until our turn, optionally requiring a new position.

    `ply_before` is `tablero.ply` just before we sent our move. The two
    conditions must hold together: `turno == miAsiento` alone could return a
    stale position if the server hasn't recorded our move yet, and `ply`
    advancing alone could be triggered by our own move.

    `ply_before=None` skips the ply condition and only waits for `turno ==
    miAsiento`. That's what's used before our first move: if we sit in asiento 1
    (black), the opening board already exists but must not be touched, and there
    is no move of ours for the server to confirm.

    Raise `TimeoutError` if the opponent doesn't move before the deadline.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    delay = POLL_MIN_DELAY
    while True:
        state = await client.fetch_state(game_id, our_seat)
        if state.finished:
            return state
        if state.our_turn and state.board is not None:
            if ply_before is None or state.board.ply > ply_before:
                return state
        if loop.time() >= deadline:
            raise TimeoutError(
                f"opponent did not move within {timeout:.0f}s "
                f"(game {game_id}, ply {ply_before})"
            )
        await asyncio.sleep(delay)
        delay = min(delay * POLL_BACKOFF, POLL_MAX_DELAY)


async def submit_move(
    client: UrkoGameClient,
    game_id: int,
    our_seat: int,
    uci: str,
    ply_before: int,
    *,
    attempts: int = MOVE_ATTEMPTS,
) -> tuple[MoveResult | None, GameState | None]:
    """Send one move, resilient to transient gateway failures.

    /v1/game/mover is not idempotent: an HTTP 502 with an HTML body can happen
    after the server records the move, so blindly resending could mean two moves
    in one turn (or, if the server rejects, the game stops with UrkoError even
    though the move was valid). So every transient failure is reconciled via the
    idempotent /v1/game/estado:

    * `ply` already passed `ply_before` or `fin` is present -> move recorded.
    * `ply` unchanged and it's still our turn -> move lost, resend.

    A permanent `UrkoError` whose message says the game already ended (the
    opponent resigned between our last estado poll and this mover call) is not
    an error: the final estado is read and returned so the caller reports the
    result instead of stopping.

    Return `(MoveResult, None)` when the gateway answers, or `(None, GameState)`
    when the result can only be confirmed from estado. Raise
    `UrkoTransientError` when every attempt fails without evidence the move
    landed.
    """
    delay = API_RETRY_DELAY
    last_error: UrkoTransientError | None = None
    for attempt in range(1, attempts + 1):
        try:
            return await client.send_move(game_id, uci), None
        except UrkoTransientError as err:
            last_error = err
            log.warning("move failed (%d/%d): %s", attempt, attempts, err)
        except UrkoError as err:
            # The opponent resigned (or the game ended) between our last estado
            # poll and this mover call. The server rejects the move with
            # "this game already ended — YOU WON ... gold". That's a result, not
            # an error: read the final estado and report it.
            if "already ended" in str(err):
                state = await client.fetch_state(game_id, our_seat)
                if state.finish is not None:
                    log.info("game already ended, reading final state")
                    return None, state
            raise

        state = await _confirm_move_landed(client, game_id, our_seat, ply_before)
        if state is not None:
            return None, state
        if attempt < attempts:
            log.warning("move %s was not recorded, resending", uci)
            await asyncio.sleep(delay)
            delay = min(delay * API_RETRY_BACKOFF, API_RETRY_MAX_DELAY)
    assert last_error is not None
    raise last_error


async def _confirm_move_landed(
    client: UrkoGameClient,
    game_id: int,
    our_seat: int,
    ply_before: int,
    *,
    polls: int = MOVE_CONFIRM_POLLS,
) -> GameState | None:
    """An estado proving our move was recorded, or None if it was lost.

    Polled several times because a 502 can appear while the server is still
    processing the move, so a single estado read may still show the old `ply`.
    """
    for poll in range(polls):
        if poll:
            await asyncio.sleep(MOVE_CONFIRM_DELAY)
        state = await client.fetch_state(game_id, our_seat)
        if state.finished:
            return state
        if state.board is not None and state.board.ply > ply_before:
            return state
    return None


async def wait_for_finish(
    client: UrkoGameClient,
    game_id: int,
    our_seat: int,
    *,
    timeout: float = FINISH_WAIT_TIMEOUT,
) -> GameState:
    """Poll estado until the server sends `fin`, or time out.

    Used when we have no legal moves (checkmate/stalemate): the server
    sometimes still reports estado "jugando" for a few seconds before
    finalizing the game, so the result is looked for here first.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    delay = POLL_MIN_DELAY
    while True:
        state = await client.fetch_state(game_id, our_seat)
        if state.finish is not None:
            return state
        if loop.time() >= deadline:
            return state
        await asyncio.sleep(delay)
        delay = min(delay * POLL_BACKOFF, POLL_MAX_DELAY)


def _local_verdict(fen: str, game_id: int, our_seat: int, moves: int) -> GameOutcome:
    """Checkmate/stalemate verdict from the FEN when the server never sends fin.

    Needs python-chess; only called in the rare case. `premio` is left unset
    (a loss/draw pays 0) and gold is re-read via /v1/game/mias in the next
    game.
    """
    try:
        import chess
    except ImportError as err:
        raise UrkoError(
            "no legal moves and the server never sent a fin; install "
            "python-chess to determine checkmate/stalemate locally"
        ) from err
    board = chess.Board(fen)
    if board.is_checkmate():
        outcome, reason = OUTCOME_LOSS, "mate"
    elif board.is_stalemate():
        outcome, reason = OUTCOME_DRAW, "stalemate"
    else:
        raise UrkoError(
            f"no legal moves but the position is neither mate nor stalemate: {fen}"
        )
    log.info("local verdict: %s (%s)", outcome, reason)
    return GameOutcome(
        game_id=game_id,
        outcome=outcome,
        reason=reason,
        prize=0,
        our_moves=moves,
        gold=None,
    )


# ---- Game flow ----
def _finish_outcome(
    finish: Finish, game_id: int, seat: int, user_id: int | None, moves: int
) -> GameOutcome:
    return GameOutcome(
        game_id=game_id,
        outcome=finish.outcome(seat, user_id),
        reason=finish.reason,
        prize=finish.prize,
        our_moves=moves,
        gold=finish.gold,
    )


async def play_game(
    client: UrkoGameClient, engine: ChessApiEngine, joined: JoinedGame
) -> GameOutcome:
    """Play one game until `fin` appears.

    Raise `TimeoutError` if the opponent never joins or stops moving, and
    `EngineError` if chess-api.com returns no move.
    """
    seat = joined.seat
    color = "white" if seat == SEAT_WHITE else "black"
    log.info(
        "game %s | seat %s (%s) | bet %s | gold left %s",
        joined.game_id,
        seat,
        color,
        joined.bet,
        joined.gold,
    )

    state = await wait_until_playing(client, joined.game_id, seat)
    if state.finish is not None:
        return _finish_outcome(state.finish, joined.game_id, seat, client.user_id, 0)
    log.info(
        "opponent: %s%s",
        state.opponent or "?",
        " (bot)" if state.opponent_is_bot else "",
    )

    moves = 0
    while True:
        if state.finish is not None:
            return _finish_outcome(
                state.finish, joined.game_id, seat, client.user_id, moves
            )
        if not state.playing:
            raise UrkoError(f"game stopped without a result (state={state.state})")
        if state.board is None:
            raise UrkoError("state is 'jugando' but no board was sent")

        # The opening board is already available once `estado` becomes
        # "jugando", but if we're asiento 1 it's white's turn. Without this
        # check, the engine would be asked for a move for the opponent and the
        # empty `legales` would make choose_move fail.
        if not state.our_turn:
            log.info(
                "ply %s | opponent's turn, waiting... (turn=%s)",
                state.board.ply,
                state.turn,
            )
            state = await wait_for_our_turn(client, joined.game_id, seat, None)
            continue

        board = state.board
        ply_before = board.ply
        fen = board.to_fen()
        log.info(
            "ply %s | our turn (%s) | %.1fs left",
            ply_before,
            color,
            (state.ms_left or 0) / 1000,
        )
        log.debug("FEN: %s", fen)

        if not state.legal_moves:
            # No legal moves left: the game is over (checkmate or stalemate).
            # The server may still report estado "jugando" for a few seconds, so
            # poll for the fin first; if it never comes, fall back to the local
            # verdict computed from the FEN.
            log.warning("no legal moves left (checkmate or stalemate)")
            state = await wait_for_finish(
                client, joined.game_id, seat, timeout=FINISH_WAIT_TIMEOUT
            )
            if state.finish is not None:
                return _finish_outcome(
                    state.finish, joined.game_id, seat, client.user_id, moves
                )
            return _local_verdict(fen, joined.game_id, seat, moves)

        move = choose_move(await engine.best_move(fen), state.legal_moves)
        result, reconciled = await submit_move(
            client, joined.game_id, seat, move, ply_before
        )
        moves += 1
        if result is None:
            # The gateway didn't answer, but estado proves the move was recorded.
            log.info("sent %s (confirmed via game state)", move)
            state = reconciled
            continue
        flags = [
            name
            for name, on in (
                ("capture", result.captured),
                ("promotion", result.promoted),
                ("check", result.check),
            )
            if on
        ]
        log.info("sent %s%s", move, f" [{', '.join(flags)}]" if flags else "")

        if result.finish is not None:
            return _finish_outcome(
                result.finish, joined.game_id, seat, client.user_id, moves
            )
        state = await wait_for_our_turn(client, joined.game_id, seat, ply_before)


# ---- Multi-account runner ----
@dataclass(frozen=True, slots=True)
class AccountReport:
    """Summary of all games for one account."""

    label: str
    games: int = 0
    wins: int = 0
    losses: int = 0
    draws: int = 0
    gold: int | None = None
    error: str | None = None

    def summary(self) -> str:
        parts = [
            f"{self.games} game(s)",
            f"{self.wins}W/{self.losses}L/{self.draws}D",
        ]
        if self.gold is not None:
            parts.append(f"gold {self.gold}")
        if self.error:
            parts.append(f"stopped: {self.error}")
        return " | ".join(parts)


async def play_account(
    label: str,
    init_data: str,
    settings: Settings,
    *,
    proxy: str | None = None,
    engine_proxies: Sequence[str] = (),
    semaphore: asyncio.Semaphore | None = None,
) -> AccountReport:
    """Play one account according to `settings`, via `proxy` when given.

    `proxy` is used for the Urko API (one proxy per account). `engine_proxies`
    is the whole proxy list the engines pick from randomly per request so
    per-IP limits are less likely to trip.

    `semaphore` gates one GAME at a time (not the whole account), so with
    unlimited play every account gets a turn instead of the first few accounts
    holding all the worker slots forever.

    A failure in one account doesn't stop the others: `UrkoError`, `EngineError`,
    `TimeoutError`, network failures, and any other unexpected exception are
    caught and reported via `AccountReport.error` so the runner can continue to
    the next account.
    """
    token = current_account.set(label)
    games = wins = losses = draws = 0
    gold: int | None = None
    error: str | None = None
    try:
        async with build_http_client(proxy=proxy) as http:
            client = UrkoGameClient(http, init_data)
            engine = build_engine(
                http,
                proxies=engine_proxies,
                stockfish_local=settings.stockfish_local,
                stockfish_path=settings.stockfish_path,
            )
            log.info(
                "starting | bet %d | %s | proxy %s | engine proxies %d",
                settings.bet,
                "unlimited games"
                if settings.unlimited
                else f"{settings.plays_per_account} game(s)",
                proxy or "none",
                len(engine_proxies),
            )
            while settings.unlimited or games < settings.plays_per_account:
                bet = settings.bet
                gold = await client.fetch_gold()
                # Unlimited mode stops here: without this check `entrar` would
                # still be called with a bet that can't be paid.
                if gold is not None and gold < bet:
                    log.info(
                        "gold %s is below the bet %s, stopping this account",
                        gold,
                        bet,
                    )
                    break
                if games:
                    await asyncio.sleep(DELAY_BETWEEN_GAMES)

                # The slot is held for one game only, so a fresh account waiting
                # on the semaphore gets its turn as soon as a game finishes.
                slot = semaphore if semaphore is not None else nullcontext()
                async with slot:
                    joined = await client.join_game(bet)
                    outcome = await play_game(client, engine, joined)
                games += 1
                if outcome.outcome == OUTCOME_WIN:
                    wins += 1
                elif outcome.outcome == OUTCOME_LOSS:
                    losses += 1
                elif outcome.outcome == OUTCOME_DRAW:
                    draws += 1
                # `gold` is only included in the fin from /v1/game/mover; if
                # the game ends via estado, the balance is re-read on the next
                # iteration.
                if outcome.gold is not None:
                    gold = outcome.gold
                log.info(
                    "game %s result: %s (%s) | prize %s | %d moves by us%s",
                    outcome.game_id,
                    outcome.outcome,
                    outcome.reason or "?",
                    outcome.prize,
                    outcome.our_moves,
                    f" | gold {outcome.gold}" if outcome.gold is not None else "",
                )
                log.info(
                    "account report: %s",
                    AccountReport(label, games, wins, losses, draws, gold).summary(),
                )
    except (UrkoError, EngineError, TimeoutError) as err:
        error = str(err)
        log.error("failed: %s", error)
    except httpx.HTTPError as err:
        error = _describe(err)
        log.error("network failure: %s", error)
    except Exception as err:
        # Safety net so an unexpected failure (malformed payload, a missing
        # optional dependency such as socksio, a bug) stops only this account
        # instead of aborting every other account inside the asyncio.gather.
        error = _describe(err)
        log.error("unexpected failure: %s", error)
    finally:
        current_account.reset(token)
    return AccountReport(label, games, wins, losses, draws, gold, error)


async def run_all(
    accounts: Sequence[str], proxies: Sequence[str], settings: Settings
) -> list[AccountReport]:
    """Run all accounts concurrently, capping concurrent GAMES at `settings.workers`.

    `asyncio.gather` keeps the reports in account order regardless of finish
    order. The semaphore is held for one GAME at a time (not one account), so
    with unlimited play every account gets a turn instead of the first
    `workers` accounts monopolizing the slots. The account label comes from a
    ContextVar, so concurrent accounts still log under their own
    `[account N]` label.
    """
    semaphore = asyncio.Semaphore(settings.workers)

    async def run_one(index: int, init_data: str) -> AccountReport:
        label = f"account {index + 1}"
        return await play_account(
            label,
            init_data,
            settings,
            proxy=select_proxy(proxies, index),
            engine_proxies=proxies,
            semaphore=semaphore,
        )

    return list(
        await asyncio.gather(
            *(run_one(i, init_data) for i, init_data in enumerate(accounts))
        )
    )


def main(argv: Sequence[str]) -> int:
    setup_logging()
    settings = Settings.from_env()
    if len(argv) > 1:
        log.warning(
            "ignoring arguments %s: all configuration comes from .env",
            list(argv[1:]),
        )

    accounts = load_accounts()
    if not accounts:
        log.error(
            "no accounts found in %s. Put one initData (tgWebAppData) string per line.",
            ACCOUNTS_FILE,
        )
        return 2

    proxies = load_proxies()
    log.info(
        "loaded %d account(s), %d proxy(ies), %d worker(s)",
        len(accounts),
        len(proxies),
        settings.workers,
    )
    if proxies and len(proxies) < len(accounts):
        log.warning(
            "fewer proxies than accounts, proxies will be reused across accounts"
        )
    if settings.workers > len(accounts):
        log.warning(
            "WORKERS=%d is higher than the number of accounts, capping to %d",
            settings.workers,
            len(accounts),
        )

    try:
        reports = asyncio.run(run_all(accounts, proxies, settings))
    except KeyboardInterrupt:
        log.info("stopped by user.")
        return 130

    return 1 if any(r.error for r in reports) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
