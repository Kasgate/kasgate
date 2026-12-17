import type { Config } from "tailwindcss";

const config: Config = {
  darkMode: "class",
  content: ["./app/**/*.{ts,tsx}", "./components/**/*.{ts,tsx}", "./lib/**/*.{ts,tsx}"],
  theme: {
    extend: {
      colors: {
        kas: {
          50: "#eef7f4",
          100: "#d6ede7",
          200: "#85ccb9",
          300: "#78c2b0",
          400: "#72b9a8",
          500: "#6bb5a3",
          600: "#4f8f80",
          700: "#3b6d62",
          800: "#2b5149",
          900: "#193135",
        },
        // Muted slate-teal neutrals (replaces Tailwind's zinc site-wide so every page shares the sage palette).
        zinc: {
          50: "#f1f6f5",
          100: "#edf3f2",
          200: "#d5e0de",
          300: "#b7c5c3",
          400: "#9aa9a7",
          500: "#7a8a88",
          600: "#586866",
          700: "#2c3a3b",
          800: "#1d292a",
          900: "#131d1e",
          950: "#0b1112",
        },
      },
      fontFamily: {
        sans: ["ui-sans-serif", "system-ui", "-apple-system", "Segoe UI", "Roboto", "Helvetica Neue", "Arial", "sans-serif"],
        mono: ["ui-monospace", "SFMono-Regular", "Menlo", "Monaco", "Consolas", "Liberation Mono", "monospace"],
      },
    },
  },
  plugins: [],
};

export default config;
