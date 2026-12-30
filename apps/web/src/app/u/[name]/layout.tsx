import type { ReactNode } from "react";
import { profileMeta } from "@/lib/profileMeta";

export async function generateMetadata({ params }: { params: Promise<{ name: string }> }) {
  const { name } = await params;
  // already percent-encoded: it comes straight from the URL
  return profileMeta(`/api/users/${name}`);
}

export default function Layout({ children }: { children: ReactNode }) {
  return children;
}
