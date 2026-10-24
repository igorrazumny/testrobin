import ContactForm from "@/components/ContactForm";
import { pageMetadata } from "@/app/seo";

export const metadata = pageMetadata(
  "/contact/",
  "Contact — TestRobin",
  "Get in touch with the TestRobin team.",
);

export default function Contact() {
  return (
    <main>
      <div className="site-wrap page">
        <h1 className="page-title">Contact</h1>
        <p className="page-lead">
          Questions about TestRobin? Send us a message and we&rsquo;ll get back to you.
        </p>
        <ContactForm />
      </div>
    </main>
  );
}
