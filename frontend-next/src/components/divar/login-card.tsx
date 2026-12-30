"use client";

// «ورود به حساب دیوار»: phone in, Divar SMS code in, done. Two steps in one
// RingDialog — the OTP window's own look (CLAUDE.md: هر دیالوگ کد باید از
// همین ظاهر استفاده کند) — opened from a button on the page, not inline, so
// the page stays short when nobody is logging a number in right now.
//
// What the server says is what the person reads (issue #42): whether Divar
// actually showed its code screen, refused (in its own words), or answered
// nothing; why a code failed and what to do about it. A code the phone's
// forwarder already delivered is picked up and tried by itself — and when
// Divar refuses one (typically the void code of an earlier request, arriving
// first) the next one is tried too, without asking Divar again. «ارسال مجدد»
// waits out the time Divar can take to text a new number, because a second
// request voids the first code.

import { KeyRound, Send } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Field, RingDialog, Section } from "@/components/panel/kit";
import { Lottie } from "@/components/ui/lottie";
import { toast } from "@/components/toaster";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { api, ApiError } from "@/lib/api";
import { faNum, parseDigits } from "@/lib/format";
import smsLottie from "@/lotties/sms.json";
import type { AuthResponse } from "./types";
import { SixDigitOtp } from "./otp-input";

const PHONE_RE = /^09\d{9}$/;
const WATCH_EVERY_MS = 2000;

/** «۲:۰۵» — minutes and seconds, in Persian digits. */
function clock(seconds: number): string {
  const m = Math.floor(seconds / 60);
  const s = seconds % 60;
  return `${faNum(m)}:${faNum(s, { minimumIntegerDigits: 2 })}`;
}

export function LoginCard() {
  const qc = useQueryClient();
  const [open, setOpen] = useState(false);
  const [phone, setPhone] = useState("");
  const [step, setStep] = useState<"phone" | "otp">("phone");
  const [code, setCode] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  // What Divar did with «ارسال کد», in the server's words.
  const [notice, setNotice] = useState("");
  // Whether to keep asking the server for a code the forwarder delivered.
  const [watching, setWatching] = useState(false);
  const [resendAt, setResendAt] = useState(0);
  const [resendLeft, setResendLeft] = useState(0);
  // Read by the forwarder poll, which must not start a check while one is
  // running or type over a code the person is entering.
  const busyRef = useRef(false);
  const codeRef = useRef("");
  // Forwarded codes the server has already handed out (they are gone from
  // it) that arrived while a check was running or the person was typing.
  // They wait here, and the newest is tried as soon as the way is clear.
  const pendingRef = useRef<string[]>([]);

  function changeCode(v: string) {
    codeRef.current = v;
    setCode(v);
  }

  function reset() {
    setOpen(false);
    setStep("phone");
    setPhone("");
    changeCode("");
    setError("");
    setNotice("");
    setWatching(false);
    setResendAt(0);
    setResendLeft(0);
    pendingRef.current = [];
  }

  /** The login is over: only a new «ارسال کد» helps, so it is not held back. */
  function endLogin() {
    pendingRef.current = [];
    setWatching(false);
    setResendAt(0);
  }

  function tryPending() {
    if (busyRef.current || codeRef.current) return;
    const next = pendingRef.current.pop();
    if (!next) return;
    changeCode(next);
    toast.info("کد از گوشی رسید", "کد ورود خودکار وارد و امتحان شد");
    void verify(next);
  }

  function backToPhone() {
    setStep("phone");
    changeCode("");
    setError("");
    setNotice("");
    setWatching(false);
  }

  async function sendCode() {
    const p = parseDigits(phone).trim();
    if (!PHONE_RE.test(p)) {
      setError("شمارهٔ موبایل معتبر وارد کنید (مثل ۰۹۱۲۳۴۵۶۷۸۹)");
      return;
    }
    setPhone(p);
    setBusy(true);
    setError("");
    try {
      const r = await api<AuthResponse>("/auth/login", { json: { phone_number: p } });
      if (r.requires_code) {
        changeCode("");
        setNotice(r.message || "");
        setStep("otp");
        setResendAt(r.retry_after ? Date.now() + r.retry_after * 1000 : 0);
        setWatching(true);
      } else {
        setError(r.message || "کد فرستاده نشد");
      }
    } catch (e) {
      setError(e instanceof ApiError ? e.message : "کد فرستاده نشد");
    } finally {
      setBusy(false);
    }
  }

  async function verify(value: string) {
    if (value.length !== 6 || busyRef.current) return;
    busyRef.current = true;
    setBusy(true);
    setError("");
    let tryNext = false;
    try {
      const r = await api<AuthResponse>(`/auth/verify?phone_number=${encodeURIComponent(phone)}`, { json: { code: value } });
      if (r.success) {
        toast.success("ورود موفق بود", phone);
        qc.invalidateQueries({ queryKey: ["divar", "cookies"] });
        qc.invalidateQueries({ queryKey: ["divar", "registry"] });
        reset();
        return;
      }
      setError(r.message || "کد درست نیست");
      changeCode("");
      if (r.login_open === false) {
        // its browser closed, or the page stopped asking for a code
        endLogin();
      } else {
        // Divar refused this code but is still on its code screen: the next
        // forwarded code goes into the same login.
        setWatching(true);
        tryNext = true;
      }
    } catch (e) {
      // 403 «شمارهٔ کس دیگری»، 409 «ری‌استارت شد، دوباره کد بگیرید»، 400 «ورودی باز نیست»:
      // whichever it is, this login cannot take another code.
      setError(e instanceof ApiError ? e.message : "کد تأیید نشد");
      changeCode("");
      endLogin();
    } finally {
      busyRef.current = false;
      setBusy(false);
    }
    if (tryNext) tryPending();
  }

  // A code the phone's forwarder delivered, tried as soon as it lands.
  useEffect(() => {
    if (!open || step !== "otp" || !watching || !phone) return;
    let stopped = false;
    const t = setInterval(async () => {
      if (stopped || busyRef.current || codeRef.current) return;
      if (pendingRef.current.length) return tryPending();
      try {
        const r = await api<{ code: string | null }>(`/scraper/login-code/${encodeURIComponent(phone)}`);
        if (stopped || !r?.code || !/^\d{6}$/.test(r.code)) return;
        // Handed out, so gone from the server: never dropped here. If a
        // check started or the person began typing meanwhile, it waits.
        pendingRef.current.push(r.code);
        tryPending();
      } catch (e) {
        // not this person's to read (no scraper permission, somebody
        // else's number): typing it by hand still works
        if (e instanceof ApiError && (e.status === 403 || e.status === 404)) setWatching(false);
      }
    }, WATCH_EVERY_MS);
    return () => {
      stopped = true;
      clearInterval(t);
    };
  }, [open, step, watching, phone]); // eslint-disable-line react-hooks/exhaustive-deps

  // «ارسال مجدد» countdown, ticked into state from the interval only.
  useEffect(() => {
    if (!resendAt) return;
    const tick = () => setResendLeft(Math.max(0, Math.ceil((resendAt - Date.now()) / 1000)));
    const t = setInterval(tick, 500);
    const first = setTimeout(tick, 0);
    return () => {
      clearInterval(t);
      clearTimeout(first);
    };
  }, [resendAt]);

  const holdResend = !!resendAt && resendLeft > 0;

  return (
    <Section
      title="ورود به حساب دیوار"
      hint="یک شمارهٔ دیوار تازه را با کد پیامکی به این پنل وصل کنید"
    >
      <Button onClick={() => setOpen(true)} className="shadow-[0_8px_24px_-8px_rgb(99_102_241/0.8)]">
        <KeyRound /> ورود با شمارهٔ تازه
      </Button>

      <RingDialog
        open={open}
        onOpenChange={(o) => (o ? setOpen(true) : reset())}
        icon={step === "phone" ? Send : KeyRound}
        title={step === "phone" ? "شمارهٔ دیوار" : "کد تأیید"}
        description={step === "phone" ? "کد تأیید دیوار به این شماره پیامک می‌شود" : `کد پیامک‌شده به ${phone} را وارد کنید`}
      >
        {step === "phone" ? (
          <form
            className="grid gap-3"
            onSubmit={(e) => {
              e.preventDefault();
              void sendCode();
            }}
          >
            <Field label="شمارهٔ موبایل دیوار" htmlFor="divar-login-phone" error={error || undefined}>
              <Input
                id="divar-login-phone"
                dir="ltr"
                inputMode="tel"
                placeholder="09123456789"
                autoFocus
                value={phone}
                onChange={(e) => setPhone(e.target.value)}
              />
            </Field>
            <Button type="submit" className="w-full" disabled={busy}>ارسال کد تأیید</Button>
            <Button type="button" variant="ghost" className="w-full" onClick={reset}>انصراف</Button>
          </form>
        ) : (
          <div className="grid gap-3">
            <Lottie animationData={smsLottie} className="mx-auto max-w-[120px]" label="در حال ارسال کد پیامکی" />
            {notice && (
              <p role="status" className="text-center text-xs leading-6 text-muted-foreground">
                {notice}
              </p>
            )}
            <SixDigitOtp value={code} onChange={changeCode} onComplete={verify} disabled={busy} autoFocus aria-label="کد تأیید دیوار" />
            {watching && !busy && (
              <p className="text-center text-xs text-muted-foreground">
                اگر فورواردر روی گوشی این شماره فعال است، کد خودش وارد و امتحان می‌شود.
              </p>
            )}
            {error && <p role="alert" className="text-center text-xs leading-6 text-destructive">{error}</p>}
            <Button className="w-full" disabled={busy || code.length !== 6} onClick={() => verify(code)}>تأیید و ورود</Button>
            <Button variant="ghost" className="w-full" disabled={busy || holdResend} onClick={backToPhone}>
              {holdResend ? `ارسال مجدد تا ${clock(resendLeft)} دیگر` : "بازگشت — ارسال مجدد"}
            </Button>
          </div>
        )}
      </RingDialog>
    </Section>
  );
}
