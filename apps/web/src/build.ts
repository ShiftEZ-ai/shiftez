/** This page's build commit: scripts/preload_web.py stamps it into index.html from ROTA_BUILD_COMMIT (empty outside an
 *  image build). With APP_VERSION (generated.ts) it is the web page's build identity, compared with the server's. */
export const WEB_COMMIT:string=typeof document==='undefined'||typeof document.querySelector!=='function'?'':
  document.querySelector<HTMLMetaElement>('meta[name="rota-web-commit"]')?.content||'';
