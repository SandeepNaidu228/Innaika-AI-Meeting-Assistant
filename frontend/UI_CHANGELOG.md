# UI Changelog

## Phase 1 — Navigation Shell ("Deep Focus" design system)

**Date:** 2026-08-12 · **Scope:** visual/interaction only · **Backend/API/logic changes: none**

### Design system introduced
- **Dark-mode-first** palette: deep navy/charcoal base (`#0b0f1a`), elevated navy surfaces, hairline
  alpha borders; `:root` is dark, `[data-theme="light"]` + `@media (prefers-color-scheme: light)`
  provide a fully-specified cool-slate light theme (both verified complete).
- **Signature accent:** electric indigo → violet gradient (`#6366f1 → #a855f7` dark,
  `#4f46e5 → #7c3aed` light) used for CTAs, active states, focus rings (`--ring`), and a new
  `--glow` token for hover emphasis.
- **Depth:** multi-layer shadow scale (`--shadow-sm…xl`) + frosted-glass surfaces
  (`--navbar-bg` rgba + `backdrop-filter`).
- **Typography:** Inter (geometric humanist sans) replaces Nunito Sans; JetBrains Mono retained.

### Shell changes
- Sidebar: deep navy in both themes, indigo active-pill with inset ring, glowing gradient brand
  logo, gradient "New Meeting" CTA.
- Navbar: frosted-glass surface, gradient "Start / Join Meeting" pill CTA, all icons now
  **lucide-react** (consistent stroke), **framer-motion** sidebar entrance + page transitions
  (`AnimatePresence` keyed on `location.pathname`), `MotionConfig reducedMotion="user"` honors
  `prefers-reduced-motion`.
- `theme-color` meta + `theme.ts` updated for the new palette (dark `#0b0f1a`, light `#f6f8fb`).

### New dependencies (pre-approved by the brief)
- `framer-motion` (page/sidebar motion, reduced-motion aware)
- `lucide-react` (icon library)

### Verification
- `tsc --noEmit` clean · `vite build` succeeds · zero changes in `src/api/`, routes, component
  props/state, or handlers · dev server confirmed serving the new tokens.

### What's left (per brief order)
1. ✅ Navigation shell (this phase)
2. ⏳ Dashboard — stat cards, meeting list, quick stats
3. ⏳ Live Meeting view — transcript feed, AI insights panel, live indicators
4. ⏳ Post-meeting view — summary, action items, key moments
5. ⏳ Settings / Integrations
6. ⏳ NewMeeting, Search, Chat, Users, EditSpeakers polish
