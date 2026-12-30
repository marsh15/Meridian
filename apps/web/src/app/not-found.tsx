import type { Metadata } from "next";
import Link from "next/link";

export const metadata: Metadata = { title: "Page not found" };

export default function NotFound() {
  return (
    <main className="wrap notfound">
      <h1>Page not found</h1>
      <p>Check the address, or start again from the markets.</p>
      <Link className="btn btn-primary" href="/">
        Back to markets
      </Link>
    </main>
  );
}
