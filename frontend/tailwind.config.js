/** @type {import('tailwindcss').Config} */
export default {
  content: ["./index.html", "./src/**/*.{js,ts,jsx,tsx}"],
  theme: {
    extend: {
      colors: {
        desk: {
          bg: "var(--desk-bg)",
          panel: "var(--desk-panel)",
          border: "var(--desk-border)",
          muted: "var(--desk-muted)",
          accent: "var(--desk-accent)",
          accentDim: "var(--desk-accent-dim)",
          warn: "var(--desk-warn)",
          text: "var(--desk-text)",
        },
      },
      fontFamily: {
        sans: ["IBM Plex Sans", "system-ui", "sans-serif"],
        mono: ["IBM Plex Mono", "ui-monospace", "monospace"],
      },
    },
  },
  plugins: [],
};