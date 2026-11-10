import type { Metadata } from "next";
import HomeCards, { type HomeCard } from "@/components/HomeCards";

// Title, description and Open Graph come from the root layout, which holds the
// home page's own (REQ-593); the canonical address is set here so that the
// not-found page, which also uses the layout's, gets none.
export const metadata: Metadata = { alternates: { canonical: "/" } };

// Structured data for search engines (REQ-593, second amendment of 2026-11-10): TestRobin as a software
// application, saying nothing the visible page does not (the description is the hero's text). TestRobin stays
// standalone (2026-11-10), so no maker is named.
const STRUCTURED_DATA = {
  "@context": "https://schema.org",
  "@type": "SoftwareApplication",
  name: "TestRobin",
  description: "AI test execution with evidence captured as it runs",
  url: "https://testrobin.ai/",
  applicationCategory: "DeveloperApplication",
  operatingSystem: "Web",
};

// Home is the short version of TestRobin, in the words of the product deck "9robots Overview and Products" of 2026-11-07
// (REQ-593, third amendment of 2026-11-07): what it is, the pain it solves and how it works; the cards carry no icon.
// The longer texts are on 9robots.ai's TestRobin page; the architecture page is the deep dive.
const features: HomeCard[] = [
  {
    id: "what-it-is",
    title: "What it is",
    text: "AI UI vision-only and AI API test execution from test cases written in plain language.",
    detail: "TestRobin reads your test case, written in plain language. An AI agent then works through your application the way a person would: no selectors, no modelling project, no code. It finds each control by what it is, not by where it sits in the page's code, so a test keeps working when the interface changes. Every step becomes evidence as it happens — the screenshot, the timestamp and a cryptographic seal — not a recording made afterwards.",
  },
  {
    id: "the-problem",
    title: "The pain it solves",
    text: "Testers and Quality are overloaded when AI can do 50–90% of manual testing and evidence collection currently done by human testers.",
    detail: (
      <ul>
        <li>{"Testers and Quality are overloaded when AI can do 50–90% of manual testing and evidence collection currently done by human testers."}</li>
        <li>{"Regression testing needs to be executed in hours after an outage while human testing takes days to weeks."}</li>
        <li>{"Minor UI changes and internal UI ID changes (for example, generated identifiers in Angular applications that can change between builds) create script maintenance effort for non-AI-based test automation."}</li>
      </ul>
    ),
  },
  {
    id: "how-it-works",
    title: "How it works",
    text: "A vision-only agent runs plain-English steps in a real browser, verifies each step before moving on, and seals every run as an evidence report.",
    detail: (
      <>
        <ul>
          <li>{"Test cases are written in plain language, with no scripts or selectors to maintain."}</li>
          <li>{"An AI agent runs them in a real browser, reading the screen like a person and choosing each next step."}</li>
          <li>{"It also flags what a script would miss: unexpected popups, error banners, layout problems."}</li>
          <li>{"Every action is recorded as it runs: screenshot, timestamp and cryptographic hash."}</li>
          <li>{"Each run produces a step-by-step evidence report."}</li>
        </ul>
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
      <script type="application/ld+json" dangerouslySetInnerHTML={{ __html: JSON.stringify(STRUCTURED_DATA) }} />
      <section className="hero">
        <div className="site-wrap hero-body">
          <h1 className="hero-title">
            <span className="hero-title-first">AI test execution</span>{" "}
            <span className="hero-title-rest">with evidence captured as it runs</span>
          </h1>
          <p className="hero-text">
            TestRobin is an AI test-execution engine. An autonomous agent drives a real
            browser based on vision only — locating elements by looking at the rendered
            screen, never by CSS or XPath selectors — and produces a step-by-step,
            tamper-evident evidence report as a PDF.
          </p>
          <div className="cta">
            <a href="https://app.testrobin.ai/demo" className="button" target="_blank" rel="noopener noreferrer">
              Live demo &rarr;
            </a>
            <a href="/architecture/" className="button">
              See the architecture &rarr;
            </a>
          </div>
        </div>
      </section>

      <section id="where-we-are" className="site-wrap home-detail">
        <h2>Where we are</h2>
        <p>Live and operational: try it at <a href="https://testrobin.ai/demo" target="_blank" rel="noopener noreferrer">testrobin.ai/demo</a></p>
      </section>

      <HomeCards cards={features} />
    </main>
  );
}
