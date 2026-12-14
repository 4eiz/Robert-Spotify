export const pagePaths = {
  overview: '/',
  families: '/families',
  members: '/members',
  payments: '/payments',
  vpn: '/vpn',
  finances: '/finances',
  settings: '/settings',
} as const;

export type Page = keyof typeof pagePaths;

export function familyPath(id: number) {
  return `/family/${id}`;
}

export function resolveRoute(pathname: string): {page: Page; familyId: number | null} | null {
  const path = pathname.replace(/\/$/, '') || '/';
  const page = (Object.keys(pagePaths) as Page[]).find(page => pagePaths[page] === path);
  if (page) return {page, familyId: null};
  const match = /^\/family\/([1-9][0-9]{0,15})$/.exec(path);
  if (!match) return null;
  const familyId = Number(match[1]);
  return Number.isSafeInteger(familyId) ? {page: 'families', familyId} : null;
}
