import { pageMetadata } from "@/app/seo";

export const metadata = pageMetadata(
  "/privacy/",
  "Privacy — TestRobin",
  "How the TestRobin website handles personal data: the contact form, Google reCAPTCHA, hosting and your requests.",
);

// REQ-593, Privacy page clause (2026-11-04): the only page on the site that names
// the company. The deploy refuses a build in which any other file does.
export default function Privacy() {
  return (
    <main>
      <div className="site-wrap page">
        <h1 className="page-title">Privacy</h1>
        <p className="page-lead">What happens to personal data on this website, and how to ask about it.</p>

        <section className="pd-section">
          <h2>Who is responsible</h2>
          <p>9RobotsAI GmbH, Switzerland, is responsible for the personal data described on this page.</p>
        </section>

        <section className="pd-section">
          <h2>The contact form</h2>
          <p>
            The contact form asks for your name, your email address and your message. We use them only to
            answer you.
          </p>
        </section>

        <section className="pd-section">
          <h2>Google reCAPTCHA</h2>
          <p>
            To keep spam out, the contact page uses Google reCAPTCHA. Google therefore receives information
            about your visit and may set its own cookies. Google&rsquo;s{" "}
            <a href="https://policies.google.com/privacy" className="form-note-link" target="_blank" rel="noopener noreferrer">privacy policy</a>{" "}
            applies to this.
          </p>
        </section>

        <section className="pd-section">
          <h2>Where a message goes</h2>
          <p>
            When you send the form, a mail service on Google Cloud in Zurich sends your message by email to
            our team&rsquo;s inbox at Google. It is kept there until it is no longer needed, or deleted sooner
            if you ask. The website itself stores nothing.
          </p>
        </section>

        <section className="pd-section">
          <h2>Hosting</h2>
          <p>
            Amazon Web Services hosts this website and processes visitors&rsquo; IP addresses to deliver its
            pages. The site sets no cookies of its own and uses no analytics.
          </p>
        </section>

        <section className="pd-section">
          <h2>Outside Switzerland</h2>
          <p>Google and Amazon may process this data outside Switzerland, including in the USA.</p>
        </section>

        <section className="pd-section">
          <h2>Your requests</h2>
          <p>
            To ask what we keep about you, or to have your message deleted, write to us through the{" "}
            <a href="/contact/" className="form-note-link">contact form</a>.
          </p>
        </section>
      </div>
    </main>
  );
}
