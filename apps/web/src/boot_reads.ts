/** Shared by the classic startup script and the app. Keep this independent of the app's module graph. */
export const SESSION_HEADER = 'X-Session-Id';
export const cataloguePath = (held: Record<string, string> | undefined, boot: boolean, department: boolean) =>
  '/api/catalogues?' + [held ? 'known=' + Object.values(held).join(',') : '',
    boot ? 'boot=true' : '', department ? 'people_scope=department' : ''].filter(Boolean).join('&');
