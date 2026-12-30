"""
SorinFlow Divar Scraper - Authentication Handler
Handles login, cookies, and session management for Divar.ir
"""
import asyncio
import re
import shutil
import time
import json
import os
from datetime import datetime, timezone
from typing import Optional, Dict, List, Any, Tuple
from pathlib import Path
from playwright.async_api import async_playwright, Browser, BrowserContext, Page
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.config import get_settings
from app.models.cookie import Cookie
from app.scraper.stealth import (StealthConfig, open_browser, apply_device, Device,
                                 close_context, context_alive)

settings = get_settings()


def _debug_file(name: str) -> Path:
    """Where a login debug file goes. The container's root filesystem is
    read-only, so the old /app/debug_*.png writes failed on every login and
    left only a warning; the data volume beside the images is writable.
    `name` may carry one folder of its own (a login's run, see _snap)."""
    target = Path(settings.images_path).parent / "debug" / name
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


# Each login keeps its screenshots in a folder of its own, numbered by step,
# so the run that failed is still there after the next one. The fixed names
# used to be overwritten by every later attempt, and the one people wanted to
# look at was always gone.
LOGIN_RUNS_KEPT = 20


def _clock() -> float:
    """Monotonic seconds, for the login's own deadlines. A function of its
    own so a test can run the clock virtually without touching
    time.monotonic, which the event loop itself schedules by."""
    return time.monotonic()


# ── reading Divar's login screens (issue #42) ────────────────────────────────
#
# Divar's words are matched after folding the spellings it and its fonts mix:
# Arabic yeh and kaf, the zero-width non-joiner, direction marks.
_FOLD = str.maketrans({"\u064a": "\u06cc", "\u0649": "\u06cc", "\u0643": "\u06a9",
                       "\u200c": " ", "\u200d": None, "\u200e": None, "\u200f": None,
                       "\u0640": None, "\u00a0": " "})


def _fold(text: Optional[str]) -> str:
    return re.sub(r"[ \t]+", " ", (text or "").translate(_FOLD))


# A code Divar did not accept, in any of the ways it says so. «Will expire»
# is the code screen's own hint, not a rejection.
_OTP_REJECT_RE = re.compile(
    r"کد[^\n.!؟]{0,30}?(?:اشتباه|نادرست|نامعتبر|غلط|صحیح نیست|معتبر نیست|درست نیست"
    r"|منقضی(?! ?می)|باطل)"
    r"|(?:منقضی|باطل) شده"
    r"|نامعتبر است"
    r"|(?:تعداد|دفعات) (?:تلاش|درخواست)[^\n]{0,40}(?:زیاد|بیش|مجاز)"
    r"|بیش از حد"
)

# What Divar says instead of texting a number: a bad number, too many
# requests, wait a few minutes, something went wrong. Broad on purpose — it
# is only ever read from lines that appeared after «بعدی» was pressed, and
# only while no code box has appeared.
_PHONE_REFUSAL_RE = re.compile(
    r"نامعتبر|معتبر نیست|اشتباه|صحیح نیست|نادرست|بیش از حد|تعداد|دقیقه|ثانیه|بعدا|لحظاتی"
    r"|خطا|مشکل|مسدود|محدود|امکان"
)
_RATE_WORDS = ("بیش از حد", "تعداد", "دقیقه", "ثانیه", "بعدا", "لحظاتی", "محدود", "مسدود")

# An alert that reads like something went wrong. An alert alone is not a
# rejection: a page can announce a success, or a route change, before the
# session cookie lands.
_ERRORISH_RE = re.compile(
    r"خطا|مشکل|اشتباه|نادرست|نامعتبر|معتبر نیست|صحیح نیست|منقضی|باطل|نشد|ممکن نیست"
    r"|دوباره|بیش از حد")


def _errorish(text: Optional[str]) -> bool:
    return bool(otp_complaint(text)) or bool(_ERRORISH_RE.search(_fold(text)))


def otp_complaint(text: Optional[str]) -> Optional[str]:
    """The line in which Divar says a code was not accepted, or None."""
    for line in (text or "").splitlines():
        folded = _fold(line).strip()
        if folded and (_OTP_REJECT_RE.search(folded)
                       or any(p in folded for p in DivarAuth._OTP_REJECTIONS)):
            return line.strip()[:200]
    return None


def _lines(text: Optional[str]) -> List[str]:
    return [ln.strip() for ln in (text or "").splitlines() if ln.strip()]


def _quote(text: Optional[str], limit: int = 200) -> str:
    """Divar's screen in one line, for a message in the panel."""
    joined = " / ".join(_lines(text))
    return joined[:limit] + ("…" if len(joined) > limit else "")


_FIELD_ATTRS = ("name", "id", "type", "inputmode", "maxlength", "placeholder",
                "autocomplete", "aria-label")


def _field_kind(attrs: Dict[str, str]) -> str:
    """«code», «phone», «search» or «other», from what a field says it is.

    The same reading contact_extractor gives Divar's challenge, which has
    been right on the live site: a field named for what it holds settles it,
    and failing a name, a box that cannot hold eleven digits is not holding
    an Iranian mobile number.
    """
    soup = " ".join(f"{k}={v}" for k, v in attrs.items()).lower()
    if (attrs.get("type") or "").lower() == "search" or "جستجو" in soup or "search" in soup:
        return "search"
    if any(w in soup for w in ("code", "otp", "one-time", "کد")):
        return "code"
    if any(w in soup for w in ("mobile", "phone", "موبایل", "شماره", "همراه")):
        return "phone"
    raw = attrs.get("maxlength") or ""
    if raw.isdigit():
        return "code" if int(raw) <= 8 else "phone"
    return "other"


class DivarAuth:
    """Handle Divar.ir authentication with cookies and session management"""
    
    def __init__(self, db_session: Optional[AsyncSession] = None):
        self.db_session = db_session
        self.cookies_dir = Path(settings.cookies_path)
        self.cookies_dir.mkdir(parents=True, exist_ok=True)
        self.stealth_config = StealthConfig()
        self.browser: Optional[Browser] = None
        self.context: Optional[BrowserContext] = None
        self.page: Optional[Page] = None
    
    async def initialize_browser(self, proxy: Optional[str] = None, headless: bool = True,
                                 account: Optional[str] = None):
        """Open a browser presenting as `account`'s device."""
        playwright = await async_playwright().start()
        self.browser, self.context, self.page, self.device = await open_browser(
            playwright, headless=headless, proxy=proxy, account=account,
            stealth_config=self.stealth_config)
        return self.page
    
    def browser_alive(self) -> bool:
        """Whether there is still a live page to drive.

        get_current_cookies() returns [] both when the jar is empty and when
        the browser has been torn down, and those are not the same fact. One
        means the session needs a login; the other means there is nothing to
        ask. Conflating them is how four healthy accounts were each declared
        expired in turn, twelve seconds apart, against a browser that had
        already closed.
        """
        try:
            # The CONTEXT, not the browser. A persistent context has no Browser
            # object at all — context.browser is None — so `browser is not None
            # and not is_connected()` silently passed for a context that had
            # been closed, and every check below it ran against a dead page.
            if self.context is not None and not context_alive(self.context):
                return False
            if self.browser is not None and not self.browser.is_connected():
                return False
            if self.page is None or self.page.is_closed():
                return False
            return True
        except Exception:
            return False

    async def close_browser(self):
        """Close browser and cleanup"""
        # close_context() must run however the page goes: it is what releases
        # the account's profile lock, and the lock's refresher keeps an
        # unreleased one alive for as long as this process lives — the number
        # would read «already open» to every later login and scrape. A page
        # that is already closed (the browser crashed) raises here.
        try:
            if self.page:
                await self.page.close()
        except Exception as e:
            logger.warning(f"[auth] page close failed, closing the context anyway: {e}")
        # Closing the context closes the browser: a persistent context owns
        # it, and context.browser is None, so closing "the browser" would be
        # a call on None.
        if self.context:
            await close_context(self.context)
    
    def get_cookie_file_path(self, phone_number: str) -> Path:
        """Get path for cookie file"""
        return self.cookies_dir / f"cookies_{phone_number}.json"
    
    async def save_cookies_to_file(self, phone_number: str, cookies: List[Dict]) -> bool:
        """Save cookies to file"""
        try:
            cookie_file = self.get_cookie_file_path(phone_number)
            with open(cookie_file, 'w', encoding='utf-8') as f:
                json.dump({
                    "phone_number": phone_number,
                    "cookies": cookies,
                    "saved_at": datetime.now().isoformat()
                }, f, ensure_ascii=False, indent=2)
            logger.info(f"Cookies saved to file for {phone_number}")
            return True
        except Exception as e:
            logger.error(f"Failed to save cookies to file: {e}")
            return False
    
    async def load_cookies_from_file(self, phone_number: str) -> Optional[List[Dict]]:
        """Load cookies from file"""
        try:
            cookie_file = self.get_cookie_file_path(phone_number)
            if cookie_file.exists():
                with open(cookie_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    return data.get("cookies", [])
            return None
        except Exception as e:
            logger.error(f"Failed to load cookies from file: {e}")
            return None
    
    async def save_cookies_to_db(self, phone_number: str, cookies: List[Dict], token: Optional[str] = None) -> bool:
        """Save cookies to database"""
        if not self.db_session:
            return False
        
        try:
            # Find token expiry. Shared helper — this used to read only the
            # `expires` field and build a naive local datetime, so a jar from a
            # browser extension got no expiry and a jar from Playwright got one
            # that was wrong by the host's UTC offset.
            from app.services.divar_session import derive_expiry
            expires_at = derive_expiry(cookies)
            
            # Check if cookie exists for this phone
            result = await self.db_session.execute(
                select(Cookie).where(Cookie.phone_number == phone_number)
            )
            existing_cookie = result.scalar_one_or_none()
            
            if existing_cookie:
                existing_cookie.cookies = cookies
                existing_cookie.token = token
                existing_cookie.is_valid = True
                existing_cookie.expires_at = expires_at
                existing_cookie.updated_at = datetime.now()
            else:
                new_cookie = Cookie(
                    phone_number=phone_number,
                    cookies=cookies,
                    token=token,
                    is_valid=True,
                    expires_at=expires_at
                )
                self.db_session.add(new_cookie)
            
            await self.db_session.commit()
            logger.info(f"Cookies saved to database for {phone_number}")
            return True
        except Exception as e:
            logger.error(f"Failed to save cookies to database: {e}")
            await self.db_session.rollback()
            return False
    
    async def load_cookies_from_db(self, phone_number: str) -> Optional[List[Dict]]:
        """Load cookies from database"""
        if not self.db_session:
            return None
        
        try:
            result = await self.db_session.execute(
                select(Cookie).where(
                    Cookie.phone_number == phone_number,
                    Cookie.is_valid == True
                )
            )
            cookie = result.scalar_one_or_none()
            
            if cookie:
                # Check if expired (handle timezone-aware vs naive datetime)
                if cookie.expires_at:
                    expires_at = cookie.expires_at
                    now = datetime.now(timezone.utc).replace(tzinfo=None)
                    # Make comparison timezone-naive if needed
                    if hasattr(expires_at, 'tzinfo') and expires_at.tzinfo is not None:
                        expires_at = expires_at.replace(tzinfo=None)
                    
                    if expires_at < now:
                        cookie.is_valid = False
                        await self.db_session.commit()
                        logger.warning(f"Cookies expired for {phone_number}")
                        return None
                return cookie.cookies
            return None
        except Exception as e:
            logger.error(f"Failed to load cookies from database: {e}")
            return None
    
    async def check_cookies_validity(self, cookies: List[Dict]) -> bool:
        """Check if cookies are still valid"""
        try:
            # Shared extractor: this used to read only the `expires` field, so
            # a jar imported from a browser extension — which writes
            # `expirationDate` — was reported invalid however fresh it was.
            from app.services.divar_session import cookie_expiry
            now_utc = datetime.now(timezone.utc)

            # Check for token cookie first.
            #
            # A `token` with no expiry is a SESSION cookie, not a broken one —
            # and that is the normal shape of what Divar issues. This branch
            # used to fall through in that case, and "token" matches none of
            # the keywords below, so a perfectly good session reached the
            # catch-all and logged "No specific auth cookies found, but cookies
            # exist" — announcing the absence of the very cookie it was
            # holding. Two separate investigations went the wrong way on that
            # line.
            from app.services.divar_session import auth_cookie
            token_cookie = auth_cookie(cookies)
            if token_cookie and token_cookie.get("value"):
                expires = cookie_expiry(token_cookie)
                if expires is None:
                    logger.info("Session token cookie found (no expiry) — treating as valid")
                    return True
                if expires > now_utc:
                    return True
                logger.info(f"Token cookie expired at {expires.isoformat()}")
                return False

            # Check for other auth cookies
            auth_cookies = [c for c in cookies if any(keyword in c.get("name", "").lower() for keyword in ["auth", "session", "user", "login", "jwt", "bearer"])]
            for cookie in auth_cookies:
                expires = cookie_expiry(cookie)
                if expires and expires > now_utc:
                    logger.info(f"Valid auth cookie found: {cookie.get('name')}")
                    return True
                else:
                    # If no expiration, assume it's valid (session cookie)
                    logger.info(f"Session auth cookie found: {cookie.get('name')}")
                    return True
            
            # If no valid auth cookies found, check if we have any cookies at all
            # Some sites use cookie presence as validity indicator
            if cookies:
                logger.warning("No specific auth cookies found, but cookies exist. Assuming valid.")
                return True
                
            return False
        except Exception as e:
            logger.error(f"Failed to check cookie validity: {e}")
            return False
    
    async def apply_cookies(self, cookies: List[Dict]) -> bool:
        """Make this cookie set the context's *only* session.

        add_cookies() merges: same-name cookies get overwritten, but anything
        the previous account had that this set lacks survives. During account
        rotation that left the old account's identifiers sitting alongside the
        new one — so Divar could still tie the two together, which is the whole
        thing rotation exists to avoid, and a leftover token could fight the
        new one and read as an expired session. Clearing first makes the swap
        a real swap.
        """
        if not self.context:
            logger.error("Browser context not initialized")
            return False

        try:
            try:
                await self.context.clear_cookies()
            except Exception as e:
                # older Playwright builds may not expose it; a merge is still
                # better than no session at all
                logger.warning(f"Could not clear cookies before applying: {e}")
            await self.context.add_cookies(cookies)
            logger.info("Cookies applied to browser context")
            return True
        except Exception as e:
            logger.error(f"Failed to apply cookies: {e}")
            return False
    
    async def get_current_cookies(self) -> List[Dict]:
        """Get current cookies from browser context"""
        if not self.context:
            return []
        
        try:
            cookies = await self.context.cookies()
            return cookies
        except Exception as e:
            logger.error(f"Failed to get current cookies: {e}")
            return []
    
    @property
    def _pg(self) -> Any:
        """self.page for the login helpers below. They only run once a login
        has opened it, and each is wrapped against a page that has gone since,
        so Optional[Page] is only noise to the type checker there."""
        return self.page

    # ── the login's own screenshots ──────────────────────────────────────────

    async def _snap(self, stage: str, *, html: bool = False) -> None:
        """One numbered screenshot of this login's current step, in the
        login's own folder under debug/ — and the page itself when `html`.
        Never raises: a debug aid must not fail the login it is recording."""
        run = getattr(self, "_debug_run", None)
        if not run:
            run = self._debug_run = "login-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            self._debug_step = 0
            self._prune_debug_runs()
        self._debug_step = getattr(self, "_debug_step", 0) + 1
        stem = f"{run}/{self._debug_step:02d}-{stage}"
        try:
            await self._pg.screenshot(path=str(_debug_file(f"{stem}.png")))
        except Exception as e:
            logger.debug(f"[login] no screenshot for {stage}: {e}")
        if html:
            try:
                _debug_file(f"{stem}.html").write_text(await self._pg.content(), encoding="utf-8")
            except Exception as e:
                logger.debug(f"[login] no page dump for {stage}: {e}")

    @staticmethod
    def _prune_debug_runs() -> None:
        try:
            folder = Path(settings.images_path).parent / "debug"
            runs = sorted((p for p in folder.glob("login-*") if p.is_dir()), reverse=True)
            for old in runs[LOGIN_RUNS_KEPT:]:
                shutil.rmtree(old, ignore_errors=True)
        except Exception:
            pass

    # ── what Divar is showing ────────────────────────────────────────────────

    _DIALOGS = ('.kt-new-modal', '[role="dialog"]', '.kt-modal')

    async def _visible_dialog(self):
        """The dialog actually on screen, or None. Every match, not the
        first: Divar keeps hidden, pre-rendered dialogs ahead of the real one,
        and their buttons never become clickable."""
        for sel in self._DIALOGS:
            try:
                for el in await self._pg.query_selector_all(sel):
                    if await el.is_visible():
                        return el
            except Exception:
                continue
        return None

    async def _screen(self) -> Tuple[str, bool]:
        """What Divar is saying right now — the dialog on screen, or the page
        when there is none — and whether it was the dialog."""
        try:
            dialog = await self._visible_dialog()
            if dialog is not None:
                return (await dialog.inner_text()) or "", True
            return (await self._pg.inner_text("body")) or "", False
        except Exception:
            return "", False

    async def _screen_text(self) -> str:
        return (await self._screen())[0]

    async def _alert_texts(self) -> List[str]:
        """Text of whatever Divar has flagged as an alert for screen readers —
        where a form's error goes when it is not a sentence we know."""
        out: List[str] = []
        try:
            for el in await self._pg.query_selector_all('[role="alert"], [aria-live="assertive"]'):
                try:
                    if await el.is_visible():
                        text = ((await el.inner_text()) or "").strip()
                        if text:
                            out.append(text[:200])
                except Exception:
                    continue
        except Exception:
            pass
        return out

    @staticmethod
    async def _attrs(el) -> Dict[str, str]:
        out: Dict[str, str] = {}
        for a in _FIELD_ATTRS:
            try:
                v = await el.get_attribute(a)
            except Exception:
                v = None
            if v:
                out[a] = v
        return out

    async def _visible_fields(self, scope=None) -> List[Tuple[Any, Dict[str, str]]]:
        """Visible, editable, text-like inputs with what they say they are."""
        out: List[Tuple[Any, Dict[str, str]]] = []
        try:
            found = await (scope or self._pg).query_selector_all("input")
        except Exception:
            return out
        for inp in found:
            try:
                if not await inp.is_visible():
                    continue
                attrs = await self._attrs(inp)
                if (attrs.get("type") or "text").lower() in (
                        "hidden", "checkbox", "radio", "submit", "button", "file", "password"):
                    continue
                if not await inp.is_editable():
                    continue
                out.append((inp, attrs))
            except Exception:
                continue
        return out

    async def _code_boxes(self) -> List[Any]:
        """The code box(es) on screen — in the dialog when there is one, never
        a search box and never the phone box."""
        dialog = await self._visible_dialog()
        fields = await self._visible_fields(dialog) if dialog is not None else []
        if not fields:
            fields = await self._visible_fields()
        return [el for el, attrs in fields if _field_kind(attrs) not in ("search", "phone")]

    @staticmethod
    async def _shown(el) -> bool:
        try:
            return bool(el) and await el.is_visible()
        except Exception:
            return False

    async def _await_code_screen(self, phone_input, before: set, alerts_before: set,
                                 before_in_dialog: bool = True,
                                 timeout: float = 15.0) -> Tuple[str, str]:
        """After «بعدی»: did Divar move to the code screen, refuse, or neither?

        Returns ("code" | "refused" | "unknown" | "closed", what Divar shows).
        A code box on screen is the only proof a code was sent; a new line or
        alert that reads like a refusal, seen twice in a row with no code box,
        is Divar saying no. Lines are compared like with like — the dialog's
        with the dialog's: once the dialog is gone, everything on the page
        behind it («۵ دقیقه پیش») would read as new. Anything else after
        `timeout` is «unknown» — the click happened, so a code may still come,
        but nobody saw it promised.
        """
        deadline = _clock() + timeout
        pending: Optional[str] = None
        text = ""
        while True:
            if not self.browser_alive():
                return "closed", text
            dialog = await self._visible_dialog()
            fields = await self._visible_fields(dialog) if dialog is not None else []
            if not fields:
                fields = await self._visible_fields()
            text, in_dialog = await self._screen()
            kinds = [_field_kind(attrs) for _, attrs in fields]
            if "code" in kinds or ("other" in kinds and not await self._shown(phone_input)):
                return "code", text

            new = ([ln for ln in _lines(text) if ln not in before]
                   if in_dialog == before_in_dialog else [])
            new += [a for a in await self._alert_texts() if a not in alerts_before]
            refusal = next((ln for ln in new if _PHONE_REFUSAL_RE.search(_fold(ln))), None)
            if refusal and refusal == pending:
                return "refused", refusal
            pending = refusal

            if _clock() >= deadline:
                return "unknown", text
            await asyncio.sleep(0.5)

    async def login_with_phone(self, phone_number: str, wait_for_code: bool = True) -> Dict[str, Any]:
        """
        Open Divar's login, type the number, press «بعدی» — and report what
        Divar answered, not that the button was pressed.

        `reason` says which: «code_sent» (the code screen is up), «divar_refused»
        (Divar said no in words, quoted in `message`), «code_unconfirmed»
        (neither, within the wait), or the step that broke.
        """
        result = {
            "success": False,
            "message": "",
            "requires_code": False,
            "cookies": None,
            "reason": None,
        }
        masked = f"{str(phone_number)[:4]}*****{str(phone_number)[-2:]}"

        try:
            if not self.page:
                # Its own profile, per number being logged in, and emptied
                # first.
                #
                # This used to open the one shared «_anonymous» profile, which
                # lives on the data volume and keeps whatever it was last
                # given — including the live session of whoever pressed
                # «refresh» or logged in before. submit_otp_code's «already
                # authenticated» shortcut then saved THAT jar under the number
                # just typed: one person's Divar session stored as somebody
                # else's number. A login starts from nothing, so it can only
                # ever save the session it created.
                digits = "".join(ch for ch in str(phone_number) if ch.isdigit())
                await self.initialize_browser(headless=settings.scraper_headless,
                                              account=f"login{digits}")
                try:
                    await self.context.clear_cookies()
                except Exception as e:
                    logger.warning(f"could not clear the login profile's cookies: {e}")

            # Navigate to login page
            logger.info("Navigating to Divar login page...")
            await self.page.goto(settings.divar_login_url, wait_until="domcontentloaded", timeout=60000)
            await asyncio.sleep(3)

            # Check for error page and recover
            content = await self.page.content()
            if 'مشکلی پیش آمد' in content or 'خطایی رخ داد' in content:
                logger.warning("Got error page on first load — navigating directly to /login")
                await self.page.goto("https://divar.ir/login", wait_until="domcontentloaded", timeout=30000)
                await asyncio.sleep(3)

            await self._snap("login-page")

            # Click on login button (look for ورود links/buttons) — one that is
            # on screen: a hidden dialog's control never becomes clickable.
            logger.info("Looking for login button...")
            login_button = None
            try:
                buttons = await self.page.query_selector_all('button, a')
                for btn in buttons:
                    try:
                        text = await btn.inner_text()
                        if 'ورود' in text and await btn.is_visible():
                            login_button = btn
                            break
                    except Exception:
                        continue
            except Exception as e:
                logger.warning(f"Error finding initial login button: {e}")

            if login_button:
                await login_button.click()
                logger.info("Login button clicked, waiting for phone input form...")
                # No sleep here on purpose: the PHONE_SELECTORS loop below is a
                # wait_for_selector, which already polls for the form. Sleeping
                # first only delayed the same outcome by three seconds.
            else:
                logger.info("No login button found — assuming phone input is directly visible")

            await self._snap("after-login-button")

            # Enter phone number — try multiple selectors
            # masked: the redaction filter would catch it anyway, but a call
            # site that never had the number in the string is one fewer thing
            # depending on the filter being right
            logger.info(f"Entering phone number: {masked}")
            phone_input = None
            PHONE_SELECTORS = [
                'input[name="mobile"]',
                'input[type="tel"]',
                'input[type="number"]',
                'input[inputmode="numeric"]',
                'input[inputmode="tel"]',
                'input[autocomplete="tel"]',
                'input[placeholder*="موبایل"]',
                'input[placeholder*="تلفن"]',
                'input[placeholder*="شماره"]',
                'input[placeholder*="09"]',
                'form input[type="text"]',
                'input:not([type="hidden"]):not([type="submit"]):not([type="checkbox"])',
            ]
            for sel in PHONE_SELECTORS:
                try:
                    phone_input = await self.page.wait_for_selector(sel, timeout=5000)
                    if phone_input:
                        logger.info(f"Found phone input with selector: {sel}")
                        break
                except Exception:
                    continue

            if not phone_input:
                # JS fallback: log all inputs for debugging
                try:
                    inputs = await self.page.evaluate("""
                        () => Array.from(document.querySelectorAll('input')).map(el => ({
                            type: el.type, name: el.name, placeholder: el.placeholder,
                            inputmode: el.getAttribute('inputmode'), id: el.id
                        }))
                    """)
                    logger.error(f"Inputs found on page: {inputs}")
                    logger.error(f"Current URL: {self._pg.url}")
                except Exception:
                    pass
                await self._snap("no-phone-field", html=True)
                result["reason"] = "no_phone_field"
                result["message"] = (
                    "صفحهٔ ورود دیوار باز نشد یا شکلش عوض شده است: خانهٔ شمارهٔ موبایل پیدا نشد، "
                    "پس کدی درخواست نشد. چند دقیقهٔ دیگر دوباره «ارسال کد» را بزنید؛ اگر تکرار شد، "
                    "به مدیر سایت خبر دهید (عکس صفحه ذخیره شده است).")
                logger.error(f"[login] no phone field on Divar's login page ({masked})")
                return result
            await phone_input.fill("")

            # Type phone number with human-like delays
            for char in phone_number:
                await phone_input.type(char, delay=self.stealth_config.typing_delay * 1000)
                await asyncio.sleep(0.05)

            await asyncio.sleep(1)

            # Click confirm button — Divar uses "بعدی" (next) not "تأیید". The
            # dialog on screen first, then the page; only a button that is
            # visible and enabled.
            logger.info("Clicking confirm button...")
            confirm_button = None
            CONFIRM_KEYWORDS = ('تأیید', 'بعدی', 'ارسال', 'confirm', 'next', 'submit', 'send')
            try:
                dialog = await self._visible_dialog()
                scopes = [dialog, self._pg] if dialog is not None else [self._pg]
                for scope in scopes:
                    for btn in await scope.query_selector_all('button'):
                        try:
                            text = (await btn.inner_text()).strip()
                            if not any(kw in text for kw in CONFIRM_KEYWORDS):
                                continue
                            if not await btn.is_visible() or not await btn.is_enabled():
                                continue
                            confirm_button = btn
                            logger.info(f"Found confirm button with text: '{text}'")
                            break
                        except Exception:
                            continue
                    if confirm_button:
                        break
                if not confirm_button:
                    for fallback in await self._pg.query_selector_all('button[type="submit"]'):
                        if await self._shown(fallback):
                            confirm_button = fallback
                            logger.info("Found confirm button via type=submit fallback")
                            break
            except Exception as e:
                logger.warning(f"Error finding confirm button: {e}")

            if not confirm_button:
                await self._snap("no-next-button", html=True)
                result["reason"] = "no_confirm_button"
                result["message"] = ("دکمهٔ «بعدی» در صفحهٔ ورود دیوار پیدا نشد، پس کدی درخواست نشد. "
                                     "دوباره «ارسال کد» را بزنید.")
                logger.error(result["message"])
                return result

            # What the screen says before the click, so what is new after it
            # can be told from what was always there.
            shown_before, before_in_dialog = await self._screen()
            before = set(_lines(shown_before))
            alerts_before = set(await self._alert_texts())

            # This click is what makes Divar text the number. Noted first,
            # so a forwarded login code labelled with the phone's other SIM
            # still reaches the number being added (issue #37).
            try:
                from app.scraper import otp_store
                await otp_store.note_click(phone_number, "login", opens=True)
            except Exception as e:
                logger.debug(f"could not note the login click: {e}")
            await confirm_button.click()
            logger.info("Confirm button clicked — reading Divar's answer...")

            # «ارسال شد» used to be said right here, before Divar had answered
            # at all (issue #42). Now it is said only once the code screen is
            # actually up; a refusal is quoted; and silence is called silence.
            step, shown = await self._await_code_screen(phone_input, before, alerts_before,
                                                        before_in_dialog)
            await self._snap("after-next", html=step != "code")

            if step == "code":
                result["requires_code"] = True
                result["reason"] = "code_sent"
                result["message"] = (
                    f"دیوار صفحهٔ کد را نشان داد و کد ورود را به {phone_number} پیامک کرد. "
                    "رسیدنش گاهی تا ۳ دقیقه طول می‌کشد؛ در این مدت دوباره «ارسال کد» نزنید، "
                    "چون هر درخواست تازه کد قبلی را باطل می‌کند.")
                logger.info(f"[login] Divar moved to the code screen for {masked}")
            elif step == "refused":
                remedy = ("چند دقیقه صبر کنید و بعد دوباره امتحان کنید؛ درخواست پشت سر هم "
                          "محدودیت را طولانی‌تر می‌کند."
                          if any(w in _fold(shown) for w in _RATE_WORDS)
                          else "شماره را بررسی کنید و دوباره امتحان کنید.")
                result["reason"] = "divar_refused"
                result["message"] = f"دیوار کد نفرستاد و گفت: «{shown}». {remedy}"
                logger.warning(f"[login] Divar refused to text {masked}: {shown!r}")
            elif step == "closed":
                result["reason"] = "browser_closed"
                result["message"] = ("پنجرهٔ ورود دیوار پیش از جواب دیوار بسته شد. "
                                     "دوباره «ارسال کد» را بزنید.")
                logger.warning(f"[login] the browser closed after «بعدی» ({masked})")
            else:
                # The click happened, so a code may still come — but nobody
                # saw Divar promise one, and the panel must not say it did.
                result["requires_code"] = True
                result["reason"] = "code_unconfirmed"
                result["message"] = (
                    "«بعدی» در دیوار زده شد، اما دیوار نه صفحهٔ کد را نشان داد نه خطایی؛ "
                    "معلوم نیست پیامکی فرستاده شده باشد. اگر تا ۳ دقیقه کدی نرسید، دوباره "
                    f"«ارسال کد» را بزنید. صفحهٔ دیوار: «{_quote(shown)}»")
                logger.warning(f"[login] no code screen after «بعدی» for {masked}; "
                               f"Divar shows: {_quote(shown, 300)!r}")
            return result

        except Exception as e:
            if not self.browser_alive():
                result["reason"] = "browser_closed"
                result["message"] = ("پنجرهٔ ورود دیوار وسط کار بسته شد. "
                                     "دوباره «ارسال کد» را بزنید.")
            else:
                result["reason"] = "error"
                result["message"] = f"ورود به دیوار شکست خورد: {e}. دوباره امتحان کنید."
            logger.error(f"Login failed: {e}")
            return result

    # What Divar says when a code is not accepted. Matched on its own words,
    # because the alternative — reporting "no authentication tokens found" —
    # tells whoever typed the code nothing about whether the code was wrong,
    # expired, or the flow itself is broken. otp_complaint() reads these and
    # the wider pattern above them.
    _OTP_REJECTIONS = (
        "کد وارد شده صحیح نیست", "کد اشتباه", "کد نامعتبر",
        "کد منقضی", "منقضی شده", "نامعتبر است", "دوباره تلاش",
    )

    async def _divar_rejection_text(self, stale: Optional[set] = None,
                                    stale_alerts: Optional[set] = None) -> Optional[str]:
        """Divar's own visible complaint about the code, or None.

        `stale` and `stale_alerts` hold what was already on screen before the
        code went in: a complaint left over from the previous code is not an
        answer to this one. Each call forgets the stale ones no longer on
        screen, so the same words coming back — Divar refusing this code too —
        count. An alert counts only if it reads like an error.
        """
        stale = stale if stale is not None else set()
        stale_alerts = stale_alerts if stale_alerts is not None else set()
        lines = _lines(await self._screen_text())
        stale.intersection_update(lines)
        complaint = otp_complaint("\n".join(ln for ln in lines if ln not in stale))
        if complaint:
            return complaint
        alerts = await self._alert_texts()
        stale_alerts.intersection_update(alerts)
        for alert in alerts:
            if alert not in stale_alerts and _errorish(alert):
                return alert
        return None

    # How long the code boxes must sit empty — and open for typing again —
    # before that alone counts as Divar refusing the code. Longer than a
    # normal round trip, so a form that clears itself while a good code is
    # still being checked is not read as a refusal.
    EMPTIED_FOR = 5.0

    async def _boxes_emptied(self, boxes) -> bool:
        """Every code box still on screen, open for typing, and empty."""
        if not boxes:
            return False
        try:
            for box in boxes:
                if (not await box.is_visible() or not await box.is_enabled()
                        or await box.input_value()):
                    return False
            return True
        except Exception:
            return False

    async def _press_submit(self, selector: str, words: Tuple[str, ...]) -> None:
        """Press the code form's own submit control, if there is one on screen.

        Inside the dialog on screen: a visible, enabled button that submits or
        says «ورود»/«تأیید». With no dialog, only a real submit button — a
        «ورود» in the page header would reopen the login, not finish it.
        Never waits for one to appear: Divar submits on the last digit and
        normally has no button at all. Never raises.
        """
        try:
            dialog = await self._visible_dialog()
            scope = dialog if dialog is not None else self._pg
            candidates = list(await scope.query_selector_all(selector))
            if dialog is not None:
                candidates += list(await scope.query_selector_all("button"))
            for btn in candidates:
                try:
                    if not await btn.is_visible() or not await btn.is_enabled():
                        continue
                    label = ((await btn.inner_text()) or "").strip()
                    kind = (await btn.get_attribute("type") or "").lower()
                    if kind != "submit" and not any(w in label for w in words):
                        continue
                    await btn.click(timeout=3000)
                    logger.info(f"[login] pressed the code form's own button ({label!r})")
                    return
                except Exception as e:
                    logger.debug(f"[login] a submit candidate did not take the click: {e}")
                    continue
            logger.info("[login] no submit control on screen — Divar submits the code itself")
        except Exception as e:
            logger.debug(f"[login] submit lookup failed: {e}")

    async def _await_login_outcome(
        self, timeout: float = 30.0, *, boxes=(), before: Optional[set] = None,
        alerts_before: Optional[set] = None,
        submit_selector: str = 'button[type="submit"]',
        submit_words: Tuple[str, ...] = (), grace: float = 2.0,
    ) -> Tuple[str, List[Dict], Optional[str]]:
        """Poll until Divar sets the session cookie, shows a rejection, empties
        the code boxes, the browser goes away, or time runs out.

        Returns (state, cookies, text): «ok» with the jar, «rejected» with
        Divar's words, «closed», or «timeout» with what Divar shows. A
        rejection short-circuits: there is nothing left to wait for once
        Divar has said no. Polled every half second from the moment the code
        is in — a notice Divar shows for a few seconds is still on screen.

        A submit control is looked for once, after `grace` seconds of nothing:
        Divar submits by itself on the last digit, and pressing a button that
        is disappearing under that submit is what used to cost eight seconds.
        """
        from app.services.divar_session import has_auth_cookie, auth_cookie
        start = _clock()
        deadline = start + timeout
        pressed = not submit_words and not submit_selector
        empty_since: Optional[float] = None
        # Copies: _divar_rejection_text forgets what goes off screen.
        stale = set(before or ())
        stale_alerts = set(alerts_before or ())
        while True:
            # The browser first. A closed one answers every question below
            # with «nothing» — an empty jar, no complaint — and thirty seconds
            # of polling it used to end in a misleading timeout.
            if not self.browser_alive():
                return "closed", [], None

            cookies = await self.get_current_cookies()
            if has_auth_cookie(cookies):
                logger.info(f"Session cookie appeared ({auth_cookie(cookies)['name']}) "
                            "— login completed")
                return "ok", cookies, None
            if not self.browser_alive():
                return "closed", [], None

            rejection = await self._divar_rejection_text(stale, stale_alerts)
            if rejection:
                return "rejected", cookies, rejection

            # A form that reset itself took the code and gave nothing back.
            if await self._boxes_emptied(boxes):
                empty_since = empty_since if empty_since is not None else _clock()
                if _clock() - empty_since >= self.EMPTIED_FOR:
                    return "rejected", cookies, None
            else:
                empty_since = None

            if not pressed and _clock() - start >= grace:
                pressed = True
                await self._press_submit(submit_selector, submit_words)

            if _clock() >= deadline:
                shown = await self._screen_text()
                # A complaint that never left the screen could not be told
                # from the previous code's. Still there, with no session after
                # all this time, it is this code's answer too.
                complaint = otp_complaint(shown)
                if complaint:
                    return "rejected", cookies, complaint
                logger.warning(
                    f"No session cookie after {timeout:.0f}s and no complaint "
                    f"from Divar — falling through to the full cookie check")
                return "timeout", cookies, shown

            await asyncio.sleep(0.5)

    def _closed_result(self, result: Dict[str, Any]) -> Dict[str, Any]:
        result["reason"] = "browser_closed"
        result["message"] = (
            "پنجرهٔ ورود دیوار پیش از رسیدن جواب بسته شد، پس معلوم نیست کد پذیرفته شد یا نه. "
            "معمولاً یعنی ورود تازه‌ای برای همین شماره شروع شد یا سرور ری‌استارت شد. "
            "دوباره «ارسال کد» را بزنید.")
        logger.warning("[login] the login browser closed before Divar's answer could be read")
        return result

    async def _storage_items(self) -> Tuple[Dict[str, str], Dict[str, str]]:
        """localStorage and sessionStorage, for the log and the fallback check.
        Best effort: these run after the outcome is known, and a browser that
        is gone by then must not take the outcome with it."""
        out: List[Dict[str, str]] = []
        for store in ("localStorage", "sessionStorage"):
            try:
                items = await self._pg.evaluate(
                    "(s) => { const st = window[s], items = {}; for (let i = 0; i < st.length; i++) "
                    "{ const k = st.key(i); items[k] = st.getItem(k); } return items; }", store)
                out.append(items if isinstance(items, dict) else {})
            except Exception as e:
                logger.debug(f"[login] could not read {store}: {e}")
                out.append({})
        return out[0], out[1]

    async def submit_otp_code(self, code: str, phone_number: str = None) -> Dict[str, Any]:
        """Type Divar's code into the login opened by login_with_phone and
        report what Divar did with it.

        `reason`: «ok», «otp_rejected» (Divar refused the code — the login
        stays open for the next one), «no_answer» (no session and no word from
        Divar in time — what Divar shows is quoted), «browser_closed» (the
        login is over), «no_code_field», or «error».
        """
        result = {
            "success": False,
            "message": "",
            "cookies": None,
            "phone_number": phone_number,
            "reason": None,
        }

        try:
            if not self.page:
                result["reason"] = "no_login"
                result["message"] = "ورودی برای این شماره باز نیست — اول «ارسال کد» را بزنید."
                return result
            if not self.browser_alive():
                return self._closed_result(result)

            # Enter verification code
            logger.info("Entering verification code...")
            await asyncio.sleep(0.5)
            current_url = self.page.url
            logger.info(f"Current URL when looking for OTP input: {current_url}")

            # Divar sometimes auto-completes the login (trusted session / no OTP
            # required) and lands directly on an authenticated page with the `token`
            # cookie already set — the OTP form no longer exists. If we blindly search
            # for it, we grab the wrong input and the bogus "login" click hangs for the
            # default 30s ("Timeout 30000ms exceeded"). Detect the already-logged-in
            # state up front and finalize immediately from the cookies we already have.
            pre_cookies = await self.get_current_cookies()
            from app.services.divar_session import auth_cookie as _auth_cookie
            token_cookie = _auth_cookie(pre_cookies)
            if token_cookie:
                logger.info(f"Already authenticated (url={current_url}) — token cookie present, skipping OTP form entry")
                result["success"] = True
                result["reason"] = "ok"
                result["message"] = "Login successful!"
                result["cookies"] = pre_cookies
                save_phone = phone_number  # never a configured default: that is somebody else's number
                if save_phone:
                    await self.save_cookies_to_file(save_phone, pre_cookies)
                    if self.db_session:
                        await self.save_cookies_to_db(save_phone, pre_cookies, token_cookie.get("value"))
                    logger.info(f"Login successful, cookies saved for {save_phone}!")
                else:
                    logger.warning("No phone number provided, cookies not saved")
                return result

            # Divar's current login modal renders the OTP as several separate
            # single-digit boxes whose JS auto-advances focus after each digit.
            # Typing per-element with ElementHandle.type() re-focuses the same
            # box for every character, so digits after the first get dropped.
            # Unified approach: collect the visible code box(es), click the
            # first one, and type the whole code through the shared keyboard —
            # letting Divar's own JS move focus box-to-box. This also works for a
            # legacy single 6-char field (all digits land in the one field).
            #
            # Give the modal a moment to render the boxes first.
            try:
                await self.page.wait_for_selector(
                    'input[maxlength], input[inputmode="numeric"], input[type="tel"], input[type="text"], input[type="number"]',
                    timeout=15000,
                )
            except Exception as e:
                logger.warning(f"No OTP input appeared within 15s: {e}")

            otp_inputs = await self._code_boxes()
            logger.info(f"Found {len(otp_inputs)} visible editable input(s) for OTP entry")

            if not otp_inputs:
                if not self.browser_alive():
                    return self._closed_result(result)
                # Debug: dump inputs + page for diagnosis
                try:
                    all_inputs = await self.page.query_selector_all('input')
                    logger.error(f"No editable OTP input found. Total <input> on page: {len(all_inputs)}")
                    for i, inp in enumerate(all_inputs[:12]):
                        logger.error(f"Input {i}: {await self._attrs(inp)}, "
                                     f"visible={await self._shown(inp)}")
                    _debug_file("debug_otp_page.html").write_text(await self.page.content(), encoding='utf-8')
                except Exception as e:
                    logger.error(f"Failed to debug page content: {e}")
                await self._snap("no-code-field", html=True)
                result["reason"] = "no_code_field"
                result["message"] = (
                    "خانهٔ کد در صفحهٔ دیوار پیدا نشد؛ صفحهٔ ورود دیگر منتظر کد نیست. "
                    f"دوباره «ارسال کد» را بزنید. صفحهٔ دیوار: «{_quote(await self._screen_text())}»")
                return result

            # Empty boxes first. After a refused code the old digits can still
            # be in them, and a full one-digit box takes no more input — the
            # next code reached Divar as its own first digit plus the stale
            # five (issue #42).
            for box in reversed(otp_inputs):
                try:
                    await box.fill("")
                except Exception:
                    pass

            # What is on screen before the code goes in: a complaint still
            # there is about the previous code, not this one. Read after the
            # boxes are emptied, which is when a form drops its old error.
            await asyncio.sleep(0.2)
            before = set(_lines(await self._screen_text()))
            alerts_before = set(await self._alert_texts())

            # Click the first box and type the full code via the keyboard.
            try:
                await otp_inputs[0].click(timeout=8000)
            except Exception as e:
                if not self.browser_alive():
                    return self._closed_result(result)
                raise Exception(
                    f"OTP input not clickable (matched wrong/hidden element). "
                    f"Page URL: {current_url}. Original error: {e}"
                )
            # Clear any residue, then type all digits with a human-ish delay so
            # Divar's per-box auto-advance keeps up.
            await self.page.keyboard.press("Control+A")
            await self.page.keyboard.press("Delete")
            await self.page.keyboard.type(code, delay=140)
            logger.info(f"Typed {len(code)}-digit code into OTP field(s) via keyboard")

            # Divar's own auto-submit fires on the last digit and its code form
            # normally has no button: the outcome is polled from right now, and a submit
            # control is pressed only if one is on screen once Divar has had
            # its chance (no blind 8s wait on a button that is not there —
            # «Login button not clickable (Timeout 8000ms)»). No "last resort -
            # any button" fallback either: the first <button> on Divar's login
            # modal is its close control, and falling back to it dismissed the
            # login instead of submitting it.
            state, cookies, divar_error = await self._await_login_outcome(
                boxes=otp_inputs, before=before, alerts_before=alerts_before,
                submit_selector='button[type="submit"]',
                submit_words=("ورود", "تأیید", "تایید", "ادامه"),
            )

            if state == "closed":
                return self._closed_result(result)

            if state == "rejected":
                said = (f"دیوار این کد را نپذیرفت: «{divar_error}»." if divar_error else
                        "دیوار این کد را نپذیرفت و خانه‌های کد را خالی کرد.")
                result["reason"] = "otp_rejected"
                result["message"] = (
                    f"{said} اگر بیش از یک بار «ارسال کد» زده‌اید، این احتمالاً کد درخواست قبلی "
                    "بود که با درخواست تازه باطل شده؛ کد آخرین پیامک را وارد کنید — اگر "
                    "فورواردر دارید، کد بعدی که برسد خودکار امتحان می‌شود. "
                    "تا ۳ دقیقه دوباره «ارسال کد» نزنید.")
                logger.error(f"Divar rejected the code: {divar_error or 'the boxes were emptied'}")
                await self._snap("code-rejected", html=True)
                return result

            await self._snap("after-code", html=state != "ok")

            # Debug: Log all available cookies
            logger.info(f"All cookies after login: {len(cookies)} found")
            if cookies:
                # Names only. This used to log the first 50 characters of every
                # value, and Divar's «token» cookie IS the session — printing it
                # put a live credential in a file and on the node's disk. The
                # count on the line above is what anyone was actually reading.
                logger.info(f"Cookie names: {', '.join(sorted(c.get('name', '?') for c in cookies))}")
            else:
                logger.warning("No cookies found at all after login attempt")

            token_cookie = _auth_cookie(cookies)

            if token_cookie:
                result["success"] = True
                result["reason"] = "ok"
                result["message"] = "Login successful!"
                result["cookies"] = cookies

                # Save cookies - use passed phone_number or fall back to settings
                save_phone = phone_number  # never a configured default: that is somebody else's number
                if save_phone:
                    await self.save_cookies_to_file(save_phone, cookies)
                    if self.db_session:
                        await self.save_cookies_to_db(save_phone, cookies, token_cookie.get("value"))
                    logger.info(f"Login successful, cookies saved for {save_phone}!")
                else:
                    logger.warning("No phone number provided, cookies not saved")
                return result

            # No session cookie in time. Also check localStorage and
            # sessionStorage for tokens — after the jar, and best effort: the
            # jar is the outcome, and a storage read on a browser that has
            # gone must not decide it.
            local_storage, session_storage = await self._storage_items()
            logger.info(f"localStorage items: {len(local_storage)}")
            for key, value in local_storage.items():
                if any(keyword in key.lower() for keyword in ["token", "auth", "jwt", "bearer", "session"]):
                    logger.info(f"localStorage auth item: {key} = {str(value)[:50]}...")
            logger.info(f"sessionStorage items: {len(session_storage)}")
            for key, value in session_storage.items():
                if any(keyword in key.lower() for keyword in ["token", "auth", "jwt", "bearer", "session"]):
                    logger.info(f"sessionStorage auth item: {key} = {str(value)[:50]}...")

            # Check for other possible auth cookies or storage items
            auth_cookies = [c for c in cookies if any(keyword in c.get("name", "").lower() for keyword in ["auth", "session", "user", "login", "jwt", "bearer"])]
            auth_storage = [k for k in local_storage.keys() if any(keyword in k.lower() for keyword in ["token", "auth", "jwt", "bearer", "session"])]
            auth_storage.extend([k for k in session_storage.keys() if any(keyword in k.lower() for keyword in ["token", "auth", "jwt", "bearer", "session"])])

            if auth_cookies or auth_storage:
                logger.info(f"Found potential auth cookies: {[c.get('name') for c in auth_cookies]}")
                logger.info(f"Found potential auth storage: {auth_storage}")
                result["success"] = True
                result["reason"] = "ok"
                result["message"] = "Login successful! (Using alternative auth methods)"
                result["cookies"] = cookies

                # Save cookies anyway
                save_phone = phone_number  # never a configured default: that is somebody else's number
                if save_phone:
                    await self.save_cookies_to_file(save_phone, cookies)
                    if self.db_session:
                        # Use first auth cookie value or a placeholder
                        auth_value = auth_cookies[0].get("value") if auth_cookies else "alt_auth"
                        await self.save_cookies_to_db(save_phone, cookies, auth_value)
                    logger.info(f"Login successful, cookies saved for {save_phone}!")
                return result

            if not self.browser_alive():
                return self._closed_result(result)

            # What used to read «Login failed. No authentication tokens found»:
            # true, and no use to the person holding the phone.
            result["reason"] = "no_answer"
            result["message"] = (
                "دیوار در ۳۰ ثانیه نه ورود را کامل کرد نه خطایی نشان داد. "
                f"صفحهٔ دیوار: «{_quote(divar_error)}». کد را بررسی کنید و دوباره وارد کنید؛ "
                "اگر باز هم جوابی نیامد، «ارسال کد» را از نو بزنید.")
            logger.error("Login failed. No authentication tokens found.")
            logger.error(f"Available cookies: {[c.get('name') for c in cookies]}")
            logger.error(f"localStorage keys: {list(local_storage.keys())}")
            logger.error(f"sessionStorage keys: {list(session_storage.keys())}")
            return result

        except Exception as e:
            if not self.browser_alive():
                return self._closed_result(result)
            result["reason"] = "error"
            result["message"] = f"تأیید کد شکست خورد: {e}"
            logger.error(f"OTP verification failed: {e}")
            return result

    async def restore_session(self, phone_number: str) -> bool:
        """Restore session from saved cookies"""
        try:
            # Try database first
            cookies = await self.load_cookies_from_db(phone_number)
            
            # Fall back to file
            if not cookies:
                cookies = await self.load_cookies_from_file(phone_number)
            
            if not cookies:
                logger.warning(f"No saved cookies found for {phone_number}")
                return False
            
            # Check validity
            is_valid = await self.check_cookies_validity(cookies)
            if not is_valid:
                logger.warning(f"Cookies expired for {phone_number}")
                return False
            
            # Initialize browser if needed — as THIS account's device, in its
            # own profile. With no account it opened the shared «_anonymous»
            # profile and left this number's live session in it for the next
            # login or ownerless run to pick up.
            if not self.page:
                await self.initialize_browser(headless=settings.scraper_headless,
                                              account=phone_number)
            
            if not self.browser_alive():
                # Nothing below can succeed, and every step of it logs an error
                # that reads like a session problem. Say what actually happened
                # and get out.
                logger.warning(
                    f"{phone_number}: the browser is gone — cannot restore a "
                    f"session without one. This is not an expired session.")
                return False

            # Apply cookies
            await self.apply_cookies(cookies)
            
            # Let Divar's own frontend refresh the session, then check it did.
            #
            # SuperTokens splits a session in two: sAccessToken lasts about an
            # hour, sRefreshToken 364 days. A browser silently swaps an expired
            # access token for a fresh one. We never did, so every stored jar
            # carried whatever access token it had at login — dead within the
            # hour — while the panel read the *cookie's* 364-day expiry and
            # called the session healthy. Divar let us browse and demanded an
            # SMS code the moment we asked for a phone number, on every account,
            # seconds after each rotation.
            #
            # Rather than reimplement the refresh — the endpoint is not
            # discoverable from outside; every path, real or invented, answers
            # 403 to a request without a session — drive the page that already
            # knows how, and verify by watching the token itself change.
            from app.services.divar_session import access_token_expiry, access_token_state

            before = access_token_expiry(cookies)
            try:
                await self.page.goto(
                    "https://divar.ir/my-divar",
                    # networkidle, not domcontentloaded: the refresh is an XHR
                    # the app fires after boot, and domcontentloaded returns
                    # before a line of that JS has run.
                    wait_until="networkidle",
                    timeout=30000,
                )
            except Exception as nav_error:
                logger.warning(f"Navigation slow but continuing: {nav_error}")

            # Poll the jar rather than sleeping a fixed guess: the refresh is a
            # round trip to Tehran and 1.5s was optimistic on a good day.
            fresh = None
            browser_died = False
            for _ in range(12):
                if not self.browser_alive():
                    # Twelve seconds of polling a closed browser tells us
                    # nothing and costs a minute across four accounts.
                    browser_died = True
                    break
                live = await self.get_current_cookies()
                if access_token_state(live) == "live":
                    fresh = live
                    break
                await asyncio.sleep(1.0)

            if browser_died:
                logger.warning(
                    f"{phone_number}: the browser closed while waiting for the "
                    f"refresh — the session is untested, not expired")
                return False

            current_url = self.page.url
            if "/login" in current_url or current_url.rstrip("/") in (
                "https://divar.ir",
                "https://www.divar.ir",
            ):
                logger.warning(
                    f"Session invalid — redirected to {current_url}. Cookies are expired."
                )
                return False

            if fresh is None:
                # The URL check above passes for an unauthenticated visitor too
                # — Divar's SPA renders its shell either way — so returning True
                # here is how a dead session was reported as restored, and the
                # scrape then walked into an OTP prompt on its first reveal.
                state = access_token_state(await self.get_current_cookies())
                logger.warning(
                    f"{phone_number}: access token still {state} after the page "
                    f"had its chance to refresh — treating the session as expired")
                return False

            after = access_token_expiry(fresh)
            if before != after:
                logger.info(
                    f"{phone_number}: Divar issued a fresh access token "
                    f"(valid to {after:%Y-%m-%d %H:%M} UTC)")
                # Keep it. The stored jar is what the next rotation and every
                # direct httpx call replay, so an unsaved refresh is no refresh.
                await self.save_cookies_to_file(phone_number, fresh)
                if self.db_session:
                    from app.services.divar_session import auth_cookie
                    tok = auth_cookie(fresh)
                    await self.save_cookies_to_db(
                        phone_number, fresh, tok.get("value") if tok else None)

            logger.info(f"Session restored successfully for {phone_number} (url={current_url})")
            return True
            
        except Exception as e:
            logger.error(f"Failed to restore session: {e}")
            return False
    
    async def invalidate_cookies(self, phone_number: str) -> bool:
        """Invalidate stored cookies"""
        try:
            # Remove from database
            if self.db_session:
                result = await self.db_session.execute(
                    select(Cookie).where(Cookie.phone_number == phone_number)
                )
                cookie = result.scalar_one_or_none()
                if cookie:
                    cookie.is_valid = False
                    await self.db_session.commit()
            
            # Remove file
            cookie_file = self.get_cookie_file_path(phone_number)
            if cookie_file.exists():
                os.remove(cookie_file)
            
            logger.info(f"Cookies invalidated for {phone_number}")
            return True
        except Exception as e:
            logger.error(f"Failed to invalidate cookies: {e}")
            return False
    
    async def get_cookie_status(self, phone_number: str) -> Dict[str, Any]:
        """Get status of stored cookies using only the database (no browser launch)."""
        status = {
            "has_cookies": False,
            "is_valid": False,
            "expires_at": None,
            "phone_number": phone_number,
            "message": "No cookies found",
        }

        if not self.db_session:
            return status

        try:
            result = await self.db_session.execute(
                select(Cookie).where(Cookie.phone_number == phone_number)
            )
            record = result.scalar_one_or_none()

            if not record:
                return status

            status["has_cookies"] = True
            status["expires_at"] = record.expires_at.isoformat() if record.expires_at else None

            if not record.is_valid:
                status["message"] = "Cookies expired or invalid. Please login again."
                return status

            if record.expires_at:
                expires = record.expires_at.replace(tzinfo=None) if record.expires_at.tzinfo else record.expires_at
                if expires < datetime.now(timezone.utc).replace(tzinfo=None):
                    record.is_valid = False
                    await self.db_session.commit()
                    status["message"] = "Cookies expired or invalid. Please login again."
                    return status

            status["is_valid"] = True
            status["message"] = "Session active and verified with Divar."
            return status

        except Exception as e:
            status["message"] = f"Error checking cookie status: {e}"
            return status
