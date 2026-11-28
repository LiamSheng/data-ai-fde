import { defineConfig } from 'astro/config';
import starlight from '@astrojs/starlight';
import starlightThemeBlack from 'starlight-theme-black';
import { SITE_NAME } from './src/config/site.ts';

// Dev only: /api/* goes to agent-service, as the load balancer routes it in production, so the page
// calls /api/chat on its own origin in both (no CORS). [2026-11-27]
const AGENT_SERVICE_URL = process.env.AGENT_SERVICE_URL ?? 'http://127.0.0.1:8000';

/**
 * Astro 7 unshifts its own dev middlewares (sec-fetch, route guard, trailing slash, base) to the front of
 * the stack in a configureServer post hook, ahead of Vite's proxy and any plugin middleware. With
 * trailingSlash 'always', /api/chat is then answered with Astro's 404 and never reaches the proxy.
 * This post hook runs after Astro's (enforce: 'post') and moves Vite's proxy back to the front.
 * It relies on Vite naming that middleware viteProxyMiddleware, so it fails startup if the name is gone (M1).
 */
function apiProxyFirst() {
  return {
    name: 'api-proxy-first',
    apply: 'serve',
    enforce: 'post',
    configureServer(server) {
      return () => {
        const stack = server.middlewares.stack;
        const i = stack.findIndex((layer) => layer.handle.name === 'viteProxyMiddleware');
        if (i < 0) throw new Error('api-proxy-first: Vite proxy middleware not found; /api would 404 in dev');
        stack.unshift(...stack.splice(i, 1));
      };
    },
  };
}

export default defineConfig({
  output: 'static',
  build: { format: 'directory' },
  trailingSlash: 'always',
  server: { host: '127.0.0.1', port: 4321 },
  vite: {
    server: { proxy: { '/api/': AGENT_SERVICE_URL } },
    plugins: [apiProxyFirst()],
  },
  integrations: [
    starlight({
      title: SITE_NAME,
      locales: { root: { label: 'English', lang: 'en' } },
      pagefind: false,
      // The Cobalt faces (src/styles/tokens.css): Familjen Grotesk heads, IBM Plex Sans body, JetBrains Mono for the field (700 for its code).
      head: [
        { tag: 'link', attrs: { rel: 'preconnect', href: 'https://fonts.googleapis.com' } },
        { tag: 'link', attrs: { rel: 'preconnect', href: 'https://fonts.gstatic.com', crossorigin: true } },
        {
          tag: 'link',
          attrs: {
            rel: 'stylesheet',
            href: 'https://fonts.googleapis.com/css2?family=Familjen+Grotesk:wght@500;600&family=IBM+Plex+Sans:wght@400;500&family=JetBrains+Mono:wght@400;500;700&display=swap',
          },
        },
      ],
      sidebar: [{ label: 'Blog', link: '/blog/' }],
      components: {
        Header: './src/components/SiteHeader.astro',
        PageTitle: './src/components/PageTitle.astro',
        ThemeProvider: './src/components/ThemeProvider.astro',
      },
      customCss: ['./src/styles/global.css'],
      plugins: [starlightThemeBlack({ docs: { showMarkdownActions: false } })],
    }),
  ],
});
