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

  // 9robots.ai's form layout (REQ-593, Look clause): the shared .pd-form classes,
  // a label above each field, name and email side by side where there is room.
  return (
    <form onSubmit={handleSubmit} className="pd-form">
      <div className="pd-form-row">
        <div className="pd-form-field">
          <label htmlFor="contact-name" className="pd-form-label pd-form-label-required">Name</label>
          <input id="contact-name" required autoComplete="name" value={name} onChange={(e) => setName(e.target.value)} placeholder="Your name" className="pd-form-input" />
        </div>
        <div className="pd-form-field">
          <label htmlFor="contact-email" className="pd-form-label pd-form-label-required">Email</label>
          <input id="contact-email" required type="email" autoComplete="email" value={email} onChange={(e) => setEmail(e.target.value)} placeholder="Your email" className="pd-form-input" />
        </div>
      </div>
      <div className="pd-form-field">
        <label htmlFor="contact-message" className="pd-form-label pd-form-label-required">Message</label>
        <textarea id="contact-message" required rows={7} value={message} onChange={(e) => setMessage(e.target.value)} placeholder="How can we help?" className="pd-form-textarea" />
      </div>
      <p className="pd-form-help">
        <span className="text-[#e75a1e]">*</span> Required fields
      </p>
      <button type="submit" disabled={status === "sending"} className="button self-start disabled:opacity-50">
        {status === "sending" ? "Sending…" : "Send message"}
      </button>
      <div>
        <p role="status" className="form-status">
          {status === "sent" && "Thanks — your message is on its way. We'll get back to you."}
          {status === "error" && "Something went wrong sending your message — please try again."}
        </p>
        <p className="form-note">
          We use your name, email address and message only to answer you.{" "}
          <a href="/privacy/" className="form-note-link">Privacy</a>
        </p>
        <p className="form-note">
          This site is protected by reCAPTCHA and the Google{" "}
          <a href="https://policies.google.com/privacy" className="form-note-link" target="_blank" rel="noopener noreferrer">Privacy Policy</a>{" "}and{" "}
          <a href="https://policies.google.com/terms" className="form-note-link" target="_blank" rel="noopener noreferrer">Terms of Service</a>{" "}apply.
        </p>
      </div>
    </form>
  );
}
