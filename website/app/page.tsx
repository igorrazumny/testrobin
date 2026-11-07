import type { Metadata } from "next";
import HomeCards, { type HomeCard } from "@/components/HomeCards";

// Title, description and Open Graph come from the root layout, which holds the
// home page's own (REQ-593); the canonical address is set here so that the
// not-found page, which also uses the layout's, gets none.
export const metadata: Metadata = { alternates: { canonical: "/" } };

// Icons in the style of the architecture page's cards (24-px line icons).
const icon = (paths: React.ReactNode) => (
  <span className="pd-card-icon">
    <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      {paths}
    </svg>
  </span>
);

// Home answers what TestRobin is, the problem it solves and how it works (REQ-593, fourth amendment of
// 2026-11-06). How it works restates the architecture page: the three parts that were
// Home's cards until then, and the way on to the page itself.
const features: HomeCard[] = [
  {
    id: "what-it-is",
    icon: icon(<><circle cx="12" cy="12" r="9" /><path d="M12 11v5" /><path d="M12 8h.01" /></>),
    title: "What it is",
    text: "AI test execution that reads your test cases, navigates your systems, and produces ALCOA+ audit-ready evidence — without code.",
    detail: "TestRobin reads your test case, written in plain language. An AI agent then works through your application the way a person would: no selectors, no modelling project, no code. It finds each control by what it is, not by where it sits in the page's code, so a test keeps working when the interface changes. Every step becomes evidence as it happens — the screenshot, the timestamp and a cryptographic seal — not a recording made afterwards.",
  },
  {
    id: "the-problem",
    icon: icon(<><path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z" /><path d="M12 9v4" /><path d="M12 17h.01" /></>),
    title: "The problem it solves",
    text: "Selector-based tests break on every UI change. Testers spend 20% of their time on screenshots and evidence write-ups instead of testing.",
    detail: "Selector-based test suites break the moment a user interface changes, and regulated interfaces change constantly. Even when tests pass, testers spend roughly 20% of their time on screenshots, timestamps and evidence write-ups for qualification runs: clerical work, not testing. TestRobin survives layout, label and selector changes, captures the evidence while the test runs, and notices what a script would never check — unexpected popups, error banners, performance anomalies, layout regressions — even on steps that technically passed.",
  },
  {
    id: "how-it-works",
    icon: icon(<><rect x="3" y="3" width="6" height="6" rx="1" /><rect x="15" y="15" width="6" height="6" rx="1" /><path d="M6 9v3a3 3 0 0 0 3 3h6" /></>),
    title: "How it works",
    text: "A vision-only agent runs plain-English steps in a real browser, verifies each step before moving on, and seals every run as an evidence report.",
    detail: (
      <>
        <h3>Vision-only execution</h3>
        <p>{"The agent works from the rendered screenshot, the same pixels a human sees, and locates elements by sight, not by CSS or XPath selectors, IDs or DOM queries. A refactor that renames a class, reshuffles the markup or swaps a component framework is therefore far less likely to break a test: the test was never bound to the markup. Locating happens on a two-level grid: the model first names a cell of a grid drawn over the screenshot, then picks the precise spot on a finer grid over that cell. It is built for the hardest case, a dense matrix form of checkboxes."}</p>
        <h3>Plain English in, qualified report out</h3>
        <p>{"Tests are written in plain English, and a compiler turns the natural-language steps into structured, executable steps. Steps name a value and a target (“Click Rarely for the DCA question”), never a position, so a test survives columns being added or reordered. Each step runs in a two-phase loop: act (find the target, then click, type or select), then verify that the page changed as intended. The agent never advances on an unverified step; a step that did not take effect fails."}</p>
        <h3>Evidence built for regulated teams</h3>
        <p>{"Every run produces a tamper-evident, step-by-step GxP evidence report as a PDF, sealed with SHA-256 and aligned to ALCOA+. A run streams from memory while it executes and is written through to PostgreSQL: runs, steps, traces and the evidence record. A finished run's evidence is durable and can be reopened; the live view and the permanent record are the same data, captured once."}</p>
        <div className="cta home-detail-cta">
          <a href="/architecture/" className="button">
            See the architecture &rarr;
          </a>
        </div>
      </>
    ),
  },
];

// The hero is built like 9robots.ai's (REQ-593, Look clause; styles in app/site.css). Its buttons are glasshood.ai's,
// in its order: Live demo, then See the architecture; Log in is in the masthead only (REQ-593, second amendment of 2026-11-07).
export default function Home() {
  return (
    <main>
      <section className="hero">
        <div className="site-wrap hero-body">
          <h1 className="hero-title">
            <span className="hero-title-first">Write a test in plain English.</span>{" "}
            <span className="hero-title-rest">An AI agent runs it in a real browser — and hands you the evidence.</span>
          </h1>
          <p className="hero-text">
            TestRobin is an AI test-execution engine. An autonomous agent drives a real
            browser based on vision only — locating elements by looking at the rendered
            screen, never by CSS or XPath selectors — and produces a step-by-step,
            tamper-evident evidence report as a PDF.
          </p>
          <div className="cta">
            <a href="https://app.testrobin.ai/demo" className="button">
              Live demo &rarr;
            </a>
            <a href="/architecture/" className="button">
              See the architecture &rarr;
            </a>
          </div>
        </div>
      </section>

      <HomeCards cards={features} />
    </main>
  );
}
