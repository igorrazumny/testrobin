"use client";

import { useEffect, useState } from "react";

// Same mail function the 9robots.ai contact form uses (REQ-593) — the message is
// source-tagged so recipients can tell the origin; no email address ever appears
// on this site. reCAPTCHA site keys are public by design; domain allow-listing
// happens server-side in the reCAPTCHA console.
const FUNCTION_URL = "https://sendcontactform-llkttegjbq-oa.a.run.app";
const RECAPTCHA_SITE_KEY = "6LeYXJ8sAAAAAE-goQsoWJpvgQOVtl_v6v0IX2QK";

declare global {
  interface Window {
    grecaptcha?: {
      execute: (key: string, opts: { action: string }) => Promise<string>;
      ready: (cb: () => void) => void;
    };
  }
}

export default function ContactForm() {
  const [name, setName] = useState("");
  const [email, setEmail] = useState("");
  const [message, setMessage] = useState("");
  const [status, setStatus] = useState<"idle" | "sending" | "sent" | "error">("idle");

  useEffect(() => {
    if (document.querySelector("script[data-recaptcha]")) return;
    const s = document.createElement("script");
    s.src = `https://www.google.com/recaptcha/api.js?render=${RECAPTCHA_SITE_KEY}`;
    s.async = true;
    s.setAttribute("data-recaptcha", "1");
    document.head.appendChild(s);
  }, []);

  // If the reCAPTCHA script never loaded, the POST still goes out with an empty
  // token and the mail function decides — identical semantics to the production
  // 9robots.ai form; the error status surfaces any rejection loudly to the user.
  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    setStatus("sending");
    try {
      let recaptchaToken = "";
      if (window.grecaptcha) {
        await new Promise<void>((r) => window.grecaptcha!.ready(r));
        recaptchaToken = await window.grecaptcha.execute(RECAPTCHA_SITE_KEY, {
          action: "contact",
        });
      }
      const res = await fetch(FUNCTION_URL, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          name,
          email,
          category: "TestRobin",
          subject: "[testrobin.ai] Contact form",
          message: `source: testrobin.ai\n\n${message}`,
          recaptchaToken,
        }),
      });
      if (res.ok) {
        setStatus("sent");
        setName("");
        setEmail("");
        setMessage("");
      } else setStatus("error");
    } catch {
      setStatus("error");
    }
  }

  const field =
    "w-full rounded-xl border border-[#e0e2e8] bg-white px-4 py-3 text-[16.5px] text-[#1a1a2e] outline-none focus:border-[#000055]";

  return (
    <form onSubmit={handleSubmit} className="max-w-[560px] space-y-4">
      <input required value={name} onChange={(e) => setName(e.target.value)} placeholder="Name" className={field} aria-label="Name" />
      <input required type="email" value={email} onChange={(e) => setEmail(e.target.value)} placeholder="Email" className={field} aria-label="Email" />
      <textarea required rows={6} value={message} onChange={(e) => setMessage(e.target.value)} placeholder="How can we help?" className={field} aria-label="Message" />
      <button
        type="submit"
        disabled={status === "sending"}
        className="px-5 py-3 rounded-xl border border-black/10 text-[19px] text-[#555555] transition-all hover:bg-[#e75a1e] hover:border-[#e75a1e] hover:text-white hover:shadow-lg disabled:opacity-50"
      >
        {status === "sending" ? "Sending…" : "Send message"}
      </button>
      <p className="text-[13px] leading-[1.5] text-[#8a90a0]">
        This site is protected by reCAPTCHA and the Google{" "}
        <a href="https://policies.google.com/privacy" className="underline" target="_blank" rel="noopener noreferrer">Privacy Policy</a>{" "}and{" "}
        <a href="https://policies.google.com/terms" className="underline" target="_blank" rel="noopener noreferrer">Terms of Service</a>{" "}apply.
      </p>
      <p role="status" className="text-[16px] text-[#555555] min-h-[24px]">
        {status === "sent" && "Thanks — your message is on its way. We'll get back to you."}
        {status === "error" && "Something went wrong sending your message — please try again."}
      </p>
    </form>
  );
}
