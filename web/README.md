This is a [Next.js](https://nextjs.org) project bootstrapped with [`create-next-app`](https://nextjs.org/docs/app/api-reference/cli/create-next-app).

## Getting Started

First, run the development server:

```bash
npm run dev
# or
yarn dev
# or
pnpm dev
# or
bun dev
```

Open [http://localhost:3000](http://localhost:3000) with your browser to see the result.

You can start editing the page by modifying `app/page.tsx`. The page auto-updates as you edit the file.

This project uses [`next/font`](https://nextjs.org/docs/app/building-your-application/optimizing/fonts) to automatically optimize and load [Geist](https://vercel.com/font), a new font family for Vercel.

## Learn More

To learn more about Next.js, take a look at the following resources:

- [Next.js Documentation](https://nextjs.org/docs) - learn about Next.js features and API.
- [Learn Next.js](https://nextjs.org/learn) - an interactive Next.js tutorial.

You can check out [the Next.js GitHub repository](https://github.com/vercel/next.js) - your feedback and contributions are welcome!

## Deploy

This repository does not deploy the website automatically. The static export
is written to `out/`, and the browser reads game data from Convex.

For a manual deployment, configure your own Convex project and replace the
upstream domain in `wrangler.jsonc` with your own before running the following
command from `web/`.

```bash
NEXT_PUBLIC_CONVEX_URL=... NEXT_PUBLIC_BLOB_BASE_URL=... bun run deploy
```

`bun run deploy` runs `next build` and then `wrangler deploy`.

- The build asks Convex for the list of games and writes one page per game.
  A game that first appears after a build has no page until the next deploy.
  The build fails rather than publish a site with no games.
- `next dev` keeps the two disk-reading API routes (`route.local.ts`) for
  watching a local game; they are left out of the export.
- Response headers are in `public/_headers`.
- Convex functions deploy with `bunx convex deploy`.
