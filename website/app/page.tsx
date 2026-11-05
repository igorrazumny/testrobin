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

const features: HomeCard[] = [
  {
    id: "vision",
    icon: icon(<><circle cx="12" cy="12" r="7" /><path d="M12 2v3M12 19v3M2 12h3M19 12h3" /><circle cx="12" cy="12" r="2" /></>),
    title: "Vision-only execution",
    text: "The agent locates elements exclusively by looking at the screen. UI refactors that rename classes or reshuffle markup are far less likely to break a test.",
    detail: "The agent works from the rendered screenshot, the same pixels a human sees, and locates elements by sight, not by CSS or XPath selectors, IDs or DOM queries. A refactor that renames a class, reshuffles the markup or swaps a component framework is therefore far less likely to break a test: the test was never bound to the markup. Locating happens on a two-level grid: the model first names a cell of a grid drawn over the screenshot, then picks the precise spot on a finer grid over that cell. It is built for the hardest case, a dense matrix form of checkboxes.",
  },
  {
    id: "plain-english",
    icon: icon(<><rect x="3" y="4" width="18" height="16" rx="2" /><path d="m7 9 3 3-3 3" /><path d="M13 15h4" /></>),
    title: "Plain English in, qualified report out",
    text: "Tests are written in natural language, compiled into structured steps, and executed in a two-phase loop — no step advances until it is verified.",
    detail: "Tests are written in plain English, and a compiler turns the natural-language steps into structured, executable steps. Steps name a value and a target (“Click Rarely for the DCA question”), never a position, so a test survives columns being added or reordered. Each step runs in a two-phase loop: act (find the target, then click, type or select), then verify that the page changed as intended. The agent never advances on an unverified step; a step that did not take effect fails.",
  },
  {
    id: "evidence",
    icon: icon(<><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z" /><path d="M14 3v5h5" /><path d="m9 14 2 2 4-4" /></>),
    title: "Evidence built for regulated teams",
    text: "Every run produces a tamper-evident, SHA-256-sealed step-by-step evidence record aligned to ALCOA+ — the record and the live view are the same data.",
    detail: "Every run produces a tamper-evident, step-by-step GxP evidence report as a PDF, sealed with SHA-256 and aligned to ALCOA+. A run streams from memory while it executes and is written through to PostgreSQL: runs, steps, traces and the evidence record. A finished run's evidence is durable and can be reopened; the live view and the permanent record are the same data, captured once.",
  },
];

// The hero is built like 9robots.ai's (REQ-593, Look clause; styles in app/site.css).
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
            <a href="/architecture/" className="button">
              See the architecture &rarr;
            </a>
            <a href="https://app.testrobin.ai" className="button">
              Log in
            </a>
          </div>
        </div>
      </section>

      <HomeCards cards={features} />
    </main>
  );
}
