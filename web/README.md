# web

Linzi's Data Lab: an Astro static site. The Map page (`/`) holds the Workspace, a
Map panel (Google Maps, Greater Vancouver) beside a Chat panel. The chat calls
`/api/chat` (agent-service); it is live in `npm run dev` and when the build sets
`PUBLIC_CHAT_ENABLED=true`, otherwise the build shows "AI chat — coming soon". The Blog (`/blog/`) is built with Starlight.

## Requirements

Node ^22.19 or 24 (`engines` in `package.json`, `.nvmrc`). The `test:*` scripts run
TypeScript directly through Node's type stripping.

## Commands

```sh
cd web
npm ci
npm run test:map
npm run test:chat
npm run check
npm run build
npm run dev -- --host 127.0.0.1 --port 4321
npm run preview -- --host 127.0.0.1 --port 4322
```

## Chat locally

`astro dev` proxies `/api/*` to agent-service (`AGENT_SERVICE_URL`, default
`http://127.0.0.1:8000`), so the page calls `/api/chat` on its own origin as in production.
Start agent-service first (see `../agent-service/README.md`), then `npm run dev`. The
debug drawer under the chat (dev only) shows each turn's router, provider, tokens and timing.

Astro 7 puts its own dev middlewares (trailing slash, route guard, ...) ahead of Vite's
proxy, and with `trailingSlash: 'always'` they answer `/api/chat` with a 404; the
`api-proxy-first` plugin in `astro.config.mjs` moves the proxy back to the front. Astro 7
also refuses to start a second dev server: if `npm run dev` prints "Dev server already
running", the old one (with the old config) is still serving. Run `npx astro dev stop` first.

## Configuration

Copy `.env.example` to `.env` and set `PUBLIC_GOOGLE_MAPS_API_KEY`. Without it the
map shows "Map setup pending" and does not load the Google Maps SDK. `PUBLIC_`
values are compiled into the browser bundle at build time; restrict the key at Google.

## Deploy (ai.linzi.info)

The site is served from a Cloud Storage bucket behind a global external Application Load
Balancer with Cloud CDN and a Google-managed certificate
(`../data-platform/infra/terraform/web_site.tf`). To publish a new version:

```sh
cd web
gcloud auth login            # once, with an account that can write to the bucket
./scripts/publish.sh         # builds, then uploads dist/ to gs://ai-linzi-info-web-26
```

`/_astro/*` is uploaded with `Cache-Control: public, max-age=31536000, immutable` and
everything else with `no-cache`; the CDN follows those headers. The Maps key is compiled
into the bundle, so it must be restricted to `https://ai.linzi.info/*` at Google.
