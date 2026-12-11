"""The loop: probe, log in when blocked, keep the session alive, back off.

Every 20 seconds it asks whether the internet answers. Online, it reloads a
keepalive page if the portal gave one. Down -- no answer at all -- it does
nothing, because a cable or an uplink cannot be logged in to. Blocked, it logs
in through the recipe the page matches, and counts the login only when the
internet answers afterwards: a portal's "welcome" page is not evidence.

Two things are slowed down on purpose. A refused password three times running
waits 15 minutes between tries, because hostels lock an ID that keeps failing,
and a locked ID is a kiosk offline until somebody visits the warden. Anything
else that fails waits a minute: retrying a page we do not understand every 20
seconds fills the journal and changes nothing.
"""

import logging
import time
from collections.abc import Callable
from pathlib import Path

import httpx

from agent.portal.probe import Probe, Verdict, probe
from agent.portal.recipes import Attempt, Context, Creds, Kind, Recipe, choose
from agent.portal.safety import Resolver, host_of, may_receive_login, resolve
from agent.portal.settings import Settings
from agent.portal.state import load_state, save_state, write_record

log = logging.getLogger("portal")

INTERVAL = 20
RETRY_AFTER_FAILURE = 60
WRONG_PASSWORD_LIMIT = 3
WRONG_PASSWORD_RETRY = 15 * 60
SHARED_WINDOW = 30 * 60
SHARED_LOGINS = 3
MAX_LAYERS = 3


def shared_id_warning(logins: list[float], now: float) -> str:
    """A login used by a phone too ends the kiosk's session, again and again."""
    recent = [moment for moment in logins if now - moment <= SHARED_WINDOW]
    if len(recent) >= SHARED_LOGINS:
        return f"another device seems to be using this ID ({len(recent)} logins in 30 min)"
    return ""


class Keeper:
    def __init__(
        self,
        *,
        load_settings: Callable[[], Settings],
        probe_client: httpx.Client,
        portal_client: httpx.Client,
        state_path: Path,
        record_path: Path,
        clock: Callable[[], float] = time.time,
        resolver: Resolver = resolve,
    ) -> None:
        self.load_settings = load_settings
        self.probe_client = probe_client
        self.portal_client = portal_client
        self.state_path = state_path
        self.record_path = record_path
        self.clock = clock
        self.resolver = resolver
        self.state = load_state(state_path)

    # -- one check ---------------------------------------------------------------

    def step(self) -> Verdict:
        settings = self.load_settings()
        now = self.clock()
        if settings.stamp != self.state.settings_stamp:
            # The login was changed by hand: whatever was refused before may
            # not be refused now.
            self.state.settings_stamp = settings.stamp
            self.state.wrong_passwords = 0
            self.state.backoff_until = 0.0

        seen = self._probe(settings)
        if seen.verdict is Verdict.ONLINE:
            self._online(settings, now)
        elif seen.verdict is Verdict.DOWN:
            self._down(now)
        else:
            self._blocked(seen, settings, now)
        save_state(self.state, self.state_path)
        return Verdict(self.state.verdict)

    def run(
        self, *, sleep: Callable[[float], None] = time.sleep, cycles: int | None = None
    ) -> None:
        done = 0
        while cycles is None or done < cycles:
            try:
                self.step()
            except Exception:  # noqa: BLE001 - one bad check must not end the service
                log.exception("the portal check failed; trying again in %s s", INTERVAL)
            done += 1
            sleep(INTERVAL)

    # -- the three answers ---------------------------------------------------------

    def _probe(self, settings: Settings) -> Probe:
        return probe(
            self.probe_client,
            self.portal_client,
            fallbacks=[settings.url, self.state.portal_url],
        )

    def _allowed(self, settings: Settings) -> tuple[str, ...]:
        saved = host_of(settings.url)
        return settings.allowed_hosts + ((saved,) if saved else ())

    def _online(self, settings: Settings, now: float) -> None:
        self.state.verdict = Verdict.ONLINE
        if self.state.down_since:
            log.info("the network is back")
            self.state.down_since = 0.0
        if self.state.keepalive_url and now >= self.state.keepalive_due:
            self._keep_alive(settings, now)

    def _keep_alive(self, settings: Settings, now: float) -> None:
        url = self.state.keepalive_url
        self.state.keepalive_due = now + max(self.state.keepalive_every, 60)
        # A Sophos keepalive carries the username, so it goes where a login may.
        if not may_receive_login(
            url, allowed_hosts=self._allowed(settings), resolver=self.resolver
        ):
            return
        try:
            self.portal_client.get(url, follow_redirects=False, timeout=15)
        except httpx.HTTPError as exc:
            log.warning("could not reload the portal's keepalive page: %s", exc)

    def _down(self, now: float) -> None:
        self.state.verdict = Verdict.DOWN
        if not self.state.down_since:
            self.state.down_since = now
            log.warning(
                "no network at all - the cable, the switch or the hostel's uplink is down. "
                "Logging in cannot fix that; still checking every %s s",
                INTERVAL,
            )

    def _blocked(self, seen: Probe, settings: Settings, now: float) -> None:
        self.state.verdict = Verdict.BLOCKED
        if not settings.complete:
            self._problem(
                "blocked by a login page, but no username and password are saved. "
                "Run: sudo printvendo-portal setup"
            )
            return
        if now < self.state.backoff_until:
            return

        ctx = Context(
            self.portal_client,
            Creds(settings.username, settings.password),
            self._allowed(settings),
            self.resolver,
        )
        tried: set[str] = set()
        current = seen
        for _ in range(MAX_LAYERS):
            url, page = current.url, current.page
            try:
                if not page:
                    url, page = ctx.page(url)
                url, page = ctx.follow(url, page)
            except httpx.HTTPError:
                pass
            recipe, url = choose(url, page, settings.url)
            self.state.portal_url = url
            if recipe is None:
                write_record(
                    self.record_path,
                    now=now,
                    url=url,
                    recipe="",
                    page=page,
                    secret=settings.password,
                )
                self._fail(
                    now,
                    f"did not recognise the login page at {url}; "
                    f"what it looked like is in {self.record_path}",
                )
                return

            attempt = recipe.login(ctx, url, page)
            write_record(
                self.record_path,
                now=now,
                url=url,
                recipe=recipe.name,
                page=page,
                secret=settings.password,
                attempt=attempt,
            )
            after = self._probe(settings)
            if after.verdict is Verdict.ONLINE:
                if attempt.kind is Kind.SUBMITTED:
                    self._logged_in(recipe, attempt, url, now)
                else:
                    self._back_by_itself()
                return
            if attempt.kind is Kind.REFUSED:
                self._wrong_password(recipe, now)
                return
            if attempt.kind is Kind.UNREACHABLE:
                # Not slowed down: the portal is the normal probe's business.
                self._problem(f"the {recipe.name} portal at {host_of(url)} did not answer")
                return
            if attempt.kind in (Kind.UNSAFE, Kind.NOT_UNDERSTOOD):
                self._fail(now, attempt.detail)
                return
            tried.add(host_of(url))
            if after.verdict is Verdict.BLOCKED and host_of(after.url) not in tried:
                log.info(
                    "logged in to the %s portal at %s; a second login page follows at %s",
                    recipe.name,
                    host_of(url),
                    host_of(after.url),
                )
                current = after
                continue
            self._fail(
                now,
                f"sent the login to the {recipe.name} portal at {host_of(url)}, "
                "but the internet is still blocked",
            )
            return
        self._fail(now, f"gave up after {MAX_LAYERS} login pages in a row")

    # -- outcomes ------------------------------------------------------------------

    def _logged_in(self, recipe: Recipe, attempt: Attempt, url: str, now: float) -> None:
        s = self.state
        s.verdict = Verdict.ONLINE
        s.wrong_passwords = 0
        s.backoff_until = 0.0
        s.problem = ""
        s.down_since = 0.0
        s.last_login_at = now
        s.last_recipe = recipe.name
        s.logins = [moment for moment in s.logins if now - moment <= SHARED_WINDOW] + [now]
        s.keepalive_url = attempt.keepalive_url
        s.keepalive_every = attempt.keepalive_every
        s.keepalive_due = now + attempt.keepalive_every if attempt.keepalive_url else 0.0
        log.info("logged in to the %s portal at %s", recipe.name, host_of(url))
        warning = shared_id_warning(s.logins, now)
        if warning:
            log.warning("%s. A login used only by this kiosk stops this.", warning)

    def _back_by_itself(self) -> None:
        # Our login never arrived, so it is not ours: claiming it would hide
        # a portal the keeper cannot log in to behind a "last login" it did not make.
        s = self.state
        s.verdict = Verdict.ONLINE
        s.backoff_until = 0.0
        s.problem = ""
        s.down_since = 0.0
        log.info(
            "the internet came back without our login "
            "(somebody logged in by hand, or the portal let us go)"
        )

    def _wrong_password(self, recipe: Recipe, now: float) -> None:
        s = self.state
        s.wrong_passwords += 1
        if s.wrong_passwords >= WRONG_PASSWORD_LIMIT:
            s.backoff_until = now + WRONG_PASSWORD_RETRY
            self._problem(
                f"the {recipe.name} portal rejected the password {s.wrong_passwords} times "
                "in a row. Trying again every 15 minutes so the ID is not locked. "
                "Fix it with: sudo printvendo-portal setup"
            )
        else:
            self._problem(
                f"the {recipe.name} portal rejected the password "
                f"({s.wrong_passwords} of {WRONG_PASSWORD_LIMIT})"
            )

    def _fail(self, now: float, message: str) -> None:
        self.state.backoff_until = now + RETRY_AFTER_FAILURE
        self._problem(message)

    def _problem(self, message: str) -> None:
        # Said once per change, so a portal down for an hour is one journal line.
        if message != self.state.problem:
            log.warning(message)
        self.state.problem = message
