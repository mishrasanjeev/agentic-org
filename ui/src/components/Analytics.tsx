import { useEffect } from "react";
import { useLocation } from "react-router";

const GA_ID = import.meta.env.VITE_GA4_ID || "";
let analyticsInitialized = false;

/** Fire a GA4 custom event. Safe to call even if GA is not loaded. */
export function trackEvent(
  eventName: string,
  params?: Record<string, string | number | boolean>,
) {
  if (!GA_ID || !window.gtag) return;
  window.gtag("event", eventName, params);
}

/** Set non-PII user properties for GA4 (role, plan). Call after login. */
export function identifyUser(props: {
  role?: string;
  plan?: string;
}) {
  if (!GA_ID || !window.gtag) return;
  window.gtag("set", "user_properties", {
    role: props.role || "",
    plan: props.plan || "",
  });
}

export default function Analytics() {
  const location = useLocation();

  useEffect(() => {
    if (!GA_ID || analyticsInitialized) return;
    analyticsInitialized = true;

    window.dataLayer = window.dataLayer || [];
    window.gtag =
      window.gtag ||
      function gtag(...args: Parameters<typeof window.gtag>) {
        window.dataLayer.push(args);
      };

    if (!document.getElementById("ga-script")) {
      const script = document.createElement("script");
      script.id = "ga-script";
      script.async = true;
      script.src = `https://www.googletagmanager.com/gtag/js?id=${GA_ID}`;
      document.head.appendChild(script);
    }

    window.gtag("js", new Date());
    window.gtag("config", GA_ID, { send_page_view: false });
  }, []);

  // Track page views on route change
  useEffect(() => {
    if (!GA_ID || !window.gtag) return;
    window.gtag("event", "page_view", {
      page_path: location.pathname,
      page_title: document.title,
    });
  }, [location]);

  return null;
}
