# ServerFS website

The v0.28.0 product website is a fully static Astro + Starlight site intended for GitHub Pages. Current product copy, installation paths and both language trees describe v0.28.0; historical evidence belongs in versioned repository records. Main pushes and candidate/Release workflows validate the build only. After the version-matched stable Release succeeds, an explicitly authorized Pages dispatch from current main with `deploy_pages=true` checks publication evidence before deploying.

## Stack

- Astro 7
- Starlight
- self-hosted Noto Sans SC Variable for deterministic Simplified Chinese glyphs
- plain CSS plus a tiny dependency-free browser script for viewport reveals
- GitHub Pages via `.github/workflows/pages.yml`

No SSR, database, serverless runtime or third-party hosting service is required.

## Design system

- Homepage direction: archival atlas and technical-engraving language, simplified through editorial spacing and restrained typography.
- Palette: warm ivory, graphite, oxblood accents and occasional muted blue; the homepage uses a consistent light paper surface.
- Typography: editorial serif headlines with the existing self-hosted Noto Sans SC Variable for Chinese body text; CJK headings use native Songti/STSong fallbacks.
- English and Simplified Chinese share one component and layout, with separately authored copy and locale-aware typography rather than a mechanically translated layout.
- Documentation uses an editorial technical-manual system with native Starlight navigation, search, light/dark theme controls and localized heading typography.
- Markdown remains the source of truth. A small build-time rehype transform wraps tables in keyboard-accessible scroll regions and converts local technical plates and captions to semantic HTML figures. Technical diagrams are paired English/Chinese SVGs under `public/figures/docs/`; their text alternatives and surrounding explanations retain the operating boundaries.
- Use native Starlight note/caution blocks only for operational boundaries that merit emphasis. Keep commands, tables, headings and policy statements intact; code-block titles are presentation metadata, not commands.
- No external font service, image CDN, animation library or additional runtime dependency is introduced.

## Languages

- English is the root/default locale: `/ServerFS_MCP/`
- Simplified Chinese is served at: `/ServerFS_MCP/zh-cn/`
- Starlight provides locale-aware docs routing and its built-in Chinese UI translations.
- The custom landing page uses one shared Astro component with a locale-specific copy dictionary.

## Local development

Requires Node.js 22.23.4 or newer, as declared in `package.json`. Use the locked dependencies (`npm ci\); the website package version is independent of the ServerFS release.

```bash
cd site
npm ci
npm run dev
```

Production build (from `site/`):

```bash
npm run build
cd ..
python3 tests/e2e/v026_site_static_acceptance.py site/dist
```

GitHub Actions is the authoritative production build and static acceptance environment. Local builds are optional development feedback; an unsupported local toolchain or native compiler failure is not a reason to alter locked site dependencies. Require the successful exact-candidate GitHub Pages build and static audit. The static acceptance check verifies page structure, local links and assets; it is not a browser interaction test.

The GitHub Pages project path is configured as `/ServerFS_MCP/` with trailing slashes in `astro.config.mjs`. Use `npm run preview` for the built site. Verify both locale landing pages and all bilingual docs/navigation targets under that base path, the custom 404 page, local assets and external links. Check narrow-screen, keyboard navigation and reduced-motion behavior. A build does not publish the site or validate live ServerFS endpoints.

## Structure

```text
site/
├── public/
├── src/
│   ├── components/           # shared landing-page components
│   ├── content/
│   │   ├── docs/             # root English docs + zh-cn translations
│   │   └── i18n/             # Starlight UI translation overrides
│   ├── pages/                # English root + zh-cn landing routes
│   └── styles/
├── astro.config.mjs
└── package.json
```

The landing page intentionally uses no React island or animation library. Motion is implemented with CSS plus a dependency-free browser script for viewport reveals; reduced-motion behavior is respected. Add a UI dependency only when a concrete interaction justifies it.
