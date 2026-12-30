// «احراز هویت دیوار»: the login-a-number flow's phone gate, the saved
// sessions list, cookie-import validation, and the root-only numbers
// registry. The sandbox cannot reach real divar.ir, so these cover what the
// UI does with the backend's own validation and ownership-filtering
// responses rather than a real Divar round trip.
const { test, expect } = require('@playwright/test');
const { signIn, watchProblems, noHorizontalScroll, scrollThrough, a11y } = require('./helpers');

test.describe('divar auth page', () => {
  test('loads clean for an owner with no saved number yet', async ({ page }) => {
    const problems = watchProblems(page);
    await signIn(page, 'owner');
    await page.goto('/panel/divar');
    await expect(page.getByRole('heading', { name: 'احراز هویت دیوار', level: 1 })).toBeVisible();
    await expect(page.getByRole('heading', { name: 'ورود به حساب دیوار' })).toBeVisible();
    await expect(page.getByRole('heading', { name: 'افزودن نشست دستی' })).toBeVisible();
    await expect(page.getByRole('heading', { name: 'نشست‌های ذخیره‌شده' })).toBeVisible();
    await expect(page.getByText('هنوز شمارهٔ دیواری وارد این حساب نشده است.')).toBeVisible();
    // not root: the registry card must not even be in the DOM
    await expect(page.getByRole('heading', { name: 'همهٔ شماره‌های دیوار و صاحبشان' })).toHaveCount(0);
    await scrollThrough(page);
    await noHorizontalScroll(page);
    expect(await a11y(page)).toEqual([]);
    expect(problems).toEqual([]);
  });

  test('a saved session shows its badges and row controls', async ({ page }) => {
    // manager1 owns a seeded, valid Divar session (scripts/seed_local.py)
    await signIn(page, 'manager1');
    await page.goto('/panel/divar');
    const row = page.locator('li').filter({ hasText: '09120000001' });
    await expect(row.getByText('معتبر')).toBeVisible();
    await expect(row.getByLabel(/روشن یا خاموش کردن شمارهٔ/)).toBeVisible();
    await expect(row.getByLabel(/بازنشانی نشست/)).toBeVisible();
    await expect(row.getByLabel(/خروج از/)).toBeVisible();
    await expect(row.getByLabel(/حذف نشست/)).toBeVisible();
  });

  test('sending a login code is a real round trip: either the code step opens or the server\'s own refusal is shown', async ({ page }) => {
    // POST /auth/login needs the caller's own verified phone first (api()
    // would open the shell's phone-gate dialog for a 403 phone_unverified);
    // with no SMS provider configured locally the gate fails open (by
    // design — phone_gate_reason), so this reaches the real endpoint, which
    // then tries to reach Divar and fails in this sandbox. Either way the
    // dialog must react, not sit frozen on a disabled button.
    await signIn(page, 'owner');
    await page.goto('/panel/divar');
    await page.getByRole('button', { name: 'ورود با شمارهٔ تازه' }).click();
    const dlg = page.getByRole('dialog', { name: 'شمارهٔ دیوار' });
    await dlg.getByLabel('شمارهٔ موبایل دیوار').fill('09123456789');
    await dlg.getByRole('button', { name: 'ارسال کد تأیید' }).click();
    await expect(dlg.getByLabel('کد تأیید دیوار').or(dlg.locator('p.text-destructive'))).toBeVisible({ timeout: 20_000 });
  });

  // Issue #42. Divar's answers are mocked at the API — the server's side of
  // them has its own tests (tests/test_divar_login_routes.py,
  // tests/test_divar_login_steps.py); these check what the dialog does with
  // them. The numbers are made up.
  test.describe('the login dialog, with Divar\'s answers mocked', () => {
    // No service worker here, or the mocks never run on WebKit (the iphone
    // project in CI). public/sw.js claims the page as soon as it activates,
    // and Playwright's WebKit does not intercept a fetch from a page a
    // service worker controls: page.route() was skipped and the e2e
    // backend's real /auth/login answered instead. Blocking the worker is
    // Playwright's own advice for page.route(), and it changes nothing the
    // dialog sees: the worker leaves /api/ to the network untouched
    // (pwa.spec.js checks that).
    test.use({ serviceWorkers: 'block' });

    const SENT = {
      success: false, requires_code: true, reason: 'code_sent', retry_after: 180, login_open: true,
      message: 'دیوار صفحهٔ کد را نشان داد و کد ورود را پیامک کرد. رسیدنش گاهی تا ۳ دقیقه طول می‌کشد؛ در این مدت دوباره «ارسال کد» نزنید.',
    };

    async function openCodeStep(page) {
      await page.goto('/panel/divar');
      await page.getByRole('button', { name: 'ورود با شمارهٔ تازه' }).click();
      const dlg = page.getByRole('dialog', { name: 'شمارهٔ دیوار' });
      await dlg.getByLabel('شمارهٔ موبایل دیوار').fill('09120000042');
      await dlg.getByRole('button', { name: 'ارسال کد تأیید' }).click();
      return page.getByRole('dialog', { name: 'کد تأیید' });
    }

    test('a refused code keeps the login open: the next forwarded code is tried, and «ارسال مجدد» waits', async ({ page }) => {
      await signIn(page, 'owner');
      // the forwarder's codes, oldest first: the void code of an earlier
      // request lands first, the right one a little later
      const forwarded = ['111111', null, '222222'];
      const tried = [];
      await page.route('**/api/auth/login', (route) => route.fulfill({ json: SENT }));
      await page.route('**/api/scraper/login-code/**', (route) =>
        route.fulfill({ json: { code: forwarded.length ? forwarded.shift() : null } }));
      await page.route('**/api/auth/verify**', (route) => {
        const { code } = route.request().postDataJSON();
        tried.push(code);
        return route.fulfill({
          json: code === '222222'
            ? { success: true, requires_code: false, reason: 'ok', login_open: false, message: 'Login successful!' }
            : { success: false, requires_code: false, reason: 'otp_rejected', login_open: true,
                message: 'دیوار این کد را نپذیرفت: «کد تأیید اشتباه است». کد آخرین پیامک را وارد کنید.' },
        });
      });

      const dlg = await openCodeStep(page);
      // what Divar did with «ارسال کد», in the server's words
      await expect(dlg.getByRole('status')).toContainText('۳ دقیقه');
      // asking again would void the code on its way
      await expect(dlg.getByRole('button', { name: /ارسال مجدد تا/ })).toBeDisabled();
      // the void code is tried and refused, with Divar's reason on screen …
      await expect(dlg.getByRole('alert')).toContainText('کد تأیید اشتباه است', { timeout: 15_000 });
      // … and the next one that arrives goes into the same login
      await expect.poll(() => tried, { timeout: 15_000 }).toEqual(['111111', '222222']);
      await expect(page.getByRole('dialog', { name: 'کد تأیید' })).toHaveCount(0);
    });

    test('a login that is over lets «ارسال مجدد» through at once', async ({ page }) => {
      await signIn(page, 'owner');
      await page.route('**/api/auth/login', (route) => route.fulfill({ json: SENT }));
      await page.route('**/api/scraper/login-code/**', (route) => route.fulfill({ json: { code: null } }));
      await page.route('**/api/auth/verify**', (route) => route.fulfill({
        json: { success: false, requires_code: false, reason: 'browser_closed', login_open: false,
                message: 'پنجرهٔ ورود دیوار پیش از رسیدن جواب بسته شد. دوباره «ارسال کد» را بزنید.' },
      }));
      const dlg = await openCodeStep(page);
      await dlg.getByLabel('کد تأیید دیوار').pressSequentially('135790');
      await expect(dlg.getByRole('alert')).toContainText('بسته شد');
      await expect(dlg.getByRole('button', { name: 'بازگشت — ارسال مجدد' })).toBeEnabled();
    });

    test('a login lost to a restart (409) lets «ارسال مجدد» through at once', async ({ page }) => {
      await signIn(page, 'owner');
      await page.route('**/api/auth/login', (route) => route.fulfill({ json: SENT }));
      await page.route('**/api/scraper/login-code/**', (route) => route.fulfill({ json: { code: null } }));
      await page.route('**/api/auth/verify**', (route) => route.fulfill({
        status: 409, json: { detail: 'ورود قبلی با ری‌استارت سرور از بین رفت — دوباره «ارسال کد» را بزنید' },
      }));
      const dlg = await openCodeStep(page);
      await dlg.getByLabel('کد تأیید دیوار').pressSequentially('135790');
      await expect(dlg.getByRole('alert')).toContainText('ری‌استارت');
      await expect(dlg.getByRole('button', { name: 'بازگشت — ارسال مجدد' })).toBeEnabled();
    });

    test('a forwarded code that lands while another code is being checked is tried next, not lost', async ({ page }) => {
      await signIn(page, 'owner');
      const tried = [];
      let checking;
      const typedCodeIsBeingChecked = new Promise((resolve) => { checking = resolve; });
      let handedOut = false;
      await page.route('**/api/auth/login', (route) => route.fulfill({ json: SENT }));
      // the forwarder's code: handed out (and gone from the server) while the
      // code the person typed is still being checked
      await page.route('**/api/scraper/login-code/**', async (route) => {
        if (handedOut) return route.fulfill({ json: { code: null } });
        handedOut = true;
        await typedCodeIsBeingChecked;
        return route.fulfill({ json: { code: '222222' } });
      });
      await page.route('**/api/auth/verify**', async (route) => {
        const { code } = route.request().postDataJSON();
        tried.push(code);
        if (code === '222222') {
          return route.fulfill({ json: { success: true, requires_code: false, reason: 'ok', login_open: false, message: 'ok' } });
        }
        checking();
        await new Promise((r) => setTimeout(r, 1500));
        return route.fulfill({ json: { success: false, requires_code: false, reason: 'otp_rejected', login_open: true,
                                       message: 'دیوار این کد را نپذیرفت: «کد تأیید اشتباه است».' } });
      });
      const dlg = await openCodeStep(page);
      await page.waitForRequest('**/api/scraper/login-code/**');
      await dlg.getByLabel('کد تأیید دیوار').pressSequentially('135790');
      await expect.poll(() => tried, { timeout: 15_000 }).toEqual(['135790', '222222']);
      await expect(page.getByRole('dialog', { name: 'کد تأیید' })).toHaveCount(0);
    });

    test('Divar refusing to text the number is said on the phone step, in its words', async ({ page }) => {
      await signIn(page, 'owner');
      await page.route('**/api/auth/login', (route) => route.fulfill({
        json: { success: false, requires_code: false, reason: 'divar_refused', login_open: false,
                message: 'دیوار کد نفرستاد و گفت: «تعداد درخواست‌ها بیش از حد مجاز است». چند دقیقه صبر کنید.' },
      }));
      await openCodeStep(page);
      const dlg = page.getByRole('dialog', { name: 'شمارهٔ دیوار' });
      await expect(dlg.getByText(/بیش از حد مجاز/)).toBeVisible();
      await expect(page.getByRole('dialog', { name: 'کد تأیید' })).toHaveCount(0);
    });
  });

  test('an invalid phone number is refused before any request is sent', async ({ page }) => {
    await signIn(page, 'owner');
    await page.goto('/panel/divar');
    await page.getByRole('button', { name: 'ورود با شمارهٔ تازه' }).click();
    const dlg = page.getByRole('dialog', { name: 'شمارهٔ دیوار' });
    await dlg.getByLabel('شمارهٔ موبایل دیوار').fill('12345');
    await dlg.getByRole('button', { name: 'ارسال کد تأیید' }).click();
    await expect(dlg.getByText('شمارهٔ موبایل معتبر وارد کنید')).toBeVisible();
  });

  test('cookie import: bad JSON and an empty jar are both refused, with the server\'s own reason shown', async ({ page }) => {
    await signIn(page, 'owner');
    await page.goto('/panel/divar');

    await page.getByLabel('شمارهٔ موبایل دیوار').fill('09123456789');
    await page.getByLabel('کوکی‌ها (JSON)').fill('{not json');
    await page.getByRole('button', { name: 'وارد کردن نشست' }).click();
    await expect(page.getByText(/فرمت JSON نادرست است/)).toBeVisible();

    // valid JSON, but an empty array: the server's own 400, reached without
    // any Divar network call (checked before the session is probed)
    await page.getByLabel('کوکی‌ها (JSON)').fill('[]');
    await page.getByRole('button', { name: 'وارد کردن نشست' }).click();
    await expect(page.getByText('هیچ کوکی‌ای ارسال نشد')).toBeVisible();

    // a jar with no session cookie: also refused before any network call
    await page.getByLabel('کوکی‌ها (JSON)').fill('[{"name":"unrelated","value":"x","domain":".divar.ir"}]');
    await page.getByRole('button', { name: 'وارد کردن نشست' }).click();
    await expect(page.getByText(/در آنچه وارد کردید وجود ندارد/)).toBeVisible();
  });

  test('the numbers registry is root-only: present for root, absent for owner and agent1', async ({ page }) => {
    await signIn(page, 'root');
    await page.goto('/panel/divar');
    await expect(page.getByRole('heading', { name: 'همهٔ شماره‌های دیوار و صاحبشان' })).toBeVisible();
    await expect(page.getByText('09120000001')).toBeVisible();
    await expect(page.getByText('09120000002')).toBeVisible();
    await scrollThrough(page);
    await noHorizontalScroll(page);
    expect(await a11y(page)).toEqual([]);
  });

  test('root: changing a number\'s owner asks for confirmation naming both sides, cancel changes nothing', async ({ page }) => {
    await signIn(page, 'root');
    await page.goto('/panel/divar');
    const row = page.getByRole('row', { name: /09120000002/ });
    const select = row.getByRole('combobox');
    const before = await select.inputValue();
    // pick the first option that is not the current owner and not «بی‌صاحب»
    const options = await select.locator('option').all();
    let target = null;
    for (const o of options) {
      const v = await o.getAttribute('value');
      if (v && v !== before) { target = v; break; }
    }
    test.skip(!target, 'no alternate owner available to test with');
    await select.selectOption(target);
    await row.getByRole('button', { name: 'ذخیره' }).click();
    const dlg = page.getByRole('dialog', { name: 'تغییر مالکیت شماره' });
    await expect(dlg).toContainText('از این پس فقط در اختیار');
    await expect(dlg).toContainText('به شمارهٔ دیگری از خودش منتقل می‌شود');
    await dlg.getByRole('button', { name: 'انصراف' }).click();
    await expect(dlg).toHaveCount(0);
    // nothing was sent: the select still shows the original owner after a reload
    await page.reload();
    await expect(page.getByRole('row', { name: /09120000002/ }).getByRole('combobox')).toHaveValue(before);
  });

  test('owner has no registry card', async ({ page }) => {
    await signIn(page, 'owner');
    await page.goto('/panel/divar');
    await expect(page.getByRole('heading', { name: 'همهٔ شماره‌های دیوار و صاحبشان' })).toHaveCount(0);
  });

  test('agent1 has no registry card', async ({ page }) => {
    await signIn(page, 'agent1');
    await page.goto('/panel/divar');
    await expect(page.getByRole('heading', { name: 'همهٔ شماره‌های دیوار و صاحبشان' })).toHaveCount(0);
  });

  test('no horizontal scroll or a11y violations on a phone, dark theme', async ({ page }) => {
    await page.emulateMedia({ colorScheme: 'dark' });
    await signIn(page, 'manager1');
    await page.goto('/panel/divar');
    await scrollThrough(page);
    await noHorizontalScroll(page);
    expect(await a11y(page)).toEqual([]);
  });
});
