// The footer on every page, as on 9robots.ai: a light gray band with the site's
// links (REQ-593, Look clause; styles in app/site.css). No company or legal text:
// that waits for a decision on the legal and privacy notices.
const links = [
  { href: "/", label: "Home" },
  { href: "/documentation/", label: "Documentation" },
  { href: "/architecture/", label: "Architecture" },
  { href: "/contact/", label: "Contact" },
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
            <a key={l.href} href={l.href} className="site-footer-link">
              {l.label}
            </a>
          ))}
        </nav>
      </div>
    </footer>
  );
}
