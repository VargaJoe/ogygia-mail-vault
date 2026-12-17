// Tailwind 4 loads this palette explicitly through input.css's @config.
// Source paths live next to that stylesheet in @source directives.
module.exports = {
  darkMode: "class",
  theme: {
    extend: {
      colors: {
        // Keep the existing UI's sRGB colors when rebuilding with Tailwind 4.
        amber: { 400: "#fbbf24" },
        blue: { 300: "#93c5fd", 400: "#60a5fa", 800: "#1e40af" },
        gray: {
          200: "#e5e7eb", 300: "#d1d5db", 400: "#9ca3af", 500: "#6b7280",
          600: "#4b5563", 700: "#374151", 800: "#1f2937", 900: "#111827",
          950: "#030712"
        },
        green: {
          300: "#86efac", 400: "#4ade80", 600: "#16a34a", 700: "#15803d",
          900: "#14532d"
        },
        orange: { 400: "#fb923c" },
        purple: { 400: "#c084fc" },
        red: {
          300: "#fca5a5", 400: "#f87171", 500: "#ef4444", 800: "#991b1b",
          900: "#7f1d1d"
        },
        yellow: {
          300: "#fde047", 400: "#facc15", 500: "#eab308", 700: "#a16207",
          800: "#854d0e", 900: "#713f12"
        },
        vault: {
          50: "#f0f5ff",
          100: "#e0ebff",
          200: "#c0d6ff",
          300: "#91b6ff",
          400: "#5c8cff",
          500: "#3366ff",
          600: "#1a4dff",
          700: "#0033cc",
          800: "#002699",
          900: "#001a66",
          950: "#000d33"
        }
      }
    }
  },
  plugins: []
};
