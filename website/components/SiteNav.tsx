"use client";

import { usePathname } from "next/navigation";

const links = [
  { href: "/", label: "Home" },
  { href: "/architecture/", label: "Architecture" },
  { href: "/contact/", label: "Contact" },
];

// "/contact" and "/contact/" are the same page.
const samePage = (a: string, b: string) => (a.replace(/\/+$/, "") || "/") === (b.replace(/\/+$/, "") || "/");

// The masthead as on 9robots.ai (REQ-593, Look clause; styles in app/site.css).
// One row from 768 px up. Below that, the logo and Log in share the first row and
// the page links wrap to a second, so nothing is squeezed (the logo never shrinks).
// The public pages show no app state (REQ-593, second amendment of 2026-11-05).
export default function SiteNav() {
  const pathname = usePathname() ?? "";
  return (
    <header className="masthead">
      <div className="site-wrap masthead-row">
        <a href="/" aria-label="TestRobin — home" className="masthead-logo">
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img src="/img/logo.png" alt="TestRobin" width={1146} height={416} />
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
          <a href="https://app.testrobin.ai" className="login-button" target="_blank" rel="noopener noreferrer">
            Log in
          </a>
        </div>
      </div>
    </header>
  );
}
