// The type of the page metadata (title, description) that Next.js puts in the HTML <head>.
import type { Metadata } from "next";
import "./globals.css";

// The browser tab title and the description search engines show.
export const metadata: Metadata = {
  title: "Counterpoint | The Debate",
  description: "Five perspectives. One verdict.",
};

// The root layout: wraps every page on the site. "children" is whichever page is being shown.
export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en" suppressHydrationWarning>
      {/* Applies the visitor's saved light/dark choice before the first paint, so the page never flashes the wrong theme. */}
      <head>
        <script
          dangerouslySetInnerHTML={{
            __html: `try{var t=localStorage.getItem("counterpoint_theme");if(t==="light"||t==="dark")document.documentElement.setAttribute("data-theme",t)}catch(e){}`,
          }}
        />
      </head>
      {/* The page body: at least full-screen height, paper background, default font and text colour. */}
      <body className="min-h-screen bg-paper font-sans text-ink">
        {/* A centred column with a maximum width and side padding that grows on medium screens and up. */}
        <div className="mx-auto max-w-content px-6 md:px-12">{children}</div>
      </body>
    </html>
  );
}
