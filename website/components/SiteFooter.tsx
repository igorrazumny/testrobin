// The footer on every page, as on 9robots.ai: a light gray band with the site's
// links (REQ-593, Look clause; styles in app/site.css). No company or legal text:
// the Privacy page (REQ-593, Privacy page clause, 2026-11-04) holds it, linked here.
const links = [
  { href: "/", label: "Home" },
  { href: "/architecture/", label: "Architecture" },
  { href: "/contact/", label: "Contact" },
  { href: "/privacy/", label: "Privacy" },
  { href: "https://app.testrobin.ai", label: "Log in" },
];

export default function SiteFooter() {
  return (
    <footer className="footer">
      <div className="site-wrap site-footer-row">
        <div className="site-footer-brand">
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img src="/img/logo.png" alt="TestRobin" />
          <p>AI test execution with GxP evidence</p>
        </div>
        <nav className="site-footer-links" aria-label="Footer">
          {links.map((l) => (
            <a
              key={l.href}
              href={l.href}
              className="site-footer-link"
              {...(l.href.startsWith("https://app.") ? { target: "_blank", rel: "noopener noreferrer" } : {})}
            >
              {l.label}
            </a>
          ))}
        </nav>
      </div>
    </footer>
  );
}
