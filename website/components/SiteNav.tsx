"use client";

import { usePathname } from "next/navigation";
import AppState from "@/components/AppState";

const links = [
  { href: "/", label: "Home" },
  { href: "/documentation/", label: "Documentation" },
  { href: "/contact/", label: "Contact" },
];

// "/contact" and "/contact/" are the same page.
const samePage = (a: string, b: string) => (a.replace(/\/+$/, "") || "/") === (b.replace(/\/+$/, "") || "/");

// The masthead as on 9robots.ai (REQ-593, Look clause; styles in app/site.css).
// One row from 768 px up. Below that, the logo and Log in share the first row and
// the page links wrap to a second, so nothing is squeezed (the logo never shrinks).
// The app's state sits left of Log in from 768 px up, and under it below that; one
// row needs about 670 px once the longest state label is shown.
export default function SiteNav() {
  const pathname = usePathname() ?? "";
  return (
    <header className="masthead">
      <div className="site-wrap masthead-row">
        <a href="/" aria-label="TestRobin — home" className="masthead-logo">
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img src="/img/logo.png" alt="TestRobin" />
        </a>
        <nav className="masthead-links" aria-label="Primary">
          {links.map((l) => (
            <a
              key={l.href}
              href={l.href}
              className="masthead-link"
              aria-current={samePage(pathname, l.href) ? "page" : undefined}
            >
              {l.label}
            </a>
          ))}
        </nav>
        <div className="masthead-entry">
          <AppState />
          <a href="https://app.testrobin.ai" className="login-button">
            Log in
          </a>
        </div>
      </div>
    </header>
  );
}
