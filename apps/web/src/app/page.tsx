import { Suspense } from "react";
import HomeScreen, { HomeFromUrl } from "@/components/HomeScreen";

/* The search and category live in the URL, which only the browser knows for a
   prerendered page. Until then the same screen shows unfiltered, so the
   static HTML has the real content and opening it needs no server round trip. */
export default function Page() {
  return (
    <Suspense fallback={<HomeScreen cat="All" urlQuery="" asksNew={false} />}>
      <HomeFromUrl />
    </Suspense>
  );
}
