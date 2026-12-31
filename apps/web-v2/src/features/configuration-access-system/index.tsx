import { useEffect, useState, type ReactNode } from 'react';
import { useQuery } from '@tanstack/react-query';
import { bootstrapSession, type Session } from '../../core/auth/session';
import { routePath } from '../../routes/manifest';
import { CollectionPage } from '../../ui/shared/CollectionPage';
import {
  AccessHistory,
  AccessPeople,
  AccessRoutes,
  AccessSupport,
} from './access';
import {
  CollectionCatalogue,
  ConfigurationHome,
  SettingsSection,
} from './configuration';
import {
  FALLBACK_DESCRIPTORS,
  descriptorForPath,
  useConfigDescriptors,
  type ConfigDescriptor,
} from './descriptors';
import {
  ConsoleOrganisations,
  SystemAudit,
  SystemDelivery,
  SystemFeedback,
  SystemImports,
  SystemOperations,
} from './system';

export * from './descriptors';
export * from './api';
export * from './configuration';
export * from './access';
export * from './system';

export type Lane2Props = { path?: string; session?: Session };

type SessionQueryResult = { data?: Session };

const access: Record<string, (props: { session?: Session }) => ReactNode> = {
  '/access/people': AccessPeople,
  '/access/routes': AccessRoutes,
  '/access/history': AccessHistory,
  '/access/support': AccessSupport,
};

const system: Record<string, (props: { session?: Session }) => ReactNode> = {
  '/system/imports': SystemImports,
  '/system/operations': SystemOperations,
  '/system/delivery': SystemDelivery,
  '/system/audit': SystemAudit,
  '/system/feedback': SystemFeedback,
  '/console/organisations': ConsoleOrganisations,
};

function initialRoutePath() {
  return typeof window === 'undefined' ? '/configuration' : routePath();
}

function landing(path: string) {
  if (path === '/access') {
    return (
      <CollectionPage title="Access & approvals">
        <p className="text-muted">Choose an access area from the navigation.</p>
      </CollectionPage>
    );
  }
  if (path === '/system') {
    return (
      <CollectionPage title="System">
        <p className="text-muted">Choose a system area from the navigation.</p>
      </CollectionPage>
    );
  }
  if (path === '/console') {
    return (
      <CollectionPage title="Platform console">
        <p className="text-muted">Choose an organisation to manage.</p>
      </CollectionPage>
    );
  }
  return null;
}

export function Lane2Route({
  path: pathProp,
  session: sessionProp,
}: Lane2Props) {
  const [address, setAddress] = useState(pathProp ?? initialRoutePath);
  const sessionQuery = useQuery<SessionQueryResult['data']>({
    queryKey: ['v2', 'session'],
    queryFn: bootstrapSession,
    enabled: !sessionProp,
  });
  const session = sessionProp ?? sessionQuery.data;
  const descriptors = useConfigDescriptors(session?.orgId, session?.deptId);

  useEffect(() => {
    if (pathProp) return;
    const update = () => setAddress(routePath());
    window.addEventListener('hashchange', update);
    window.addEventListener('popstate', update);
    update();
    return () => {
      window.removeEventListener('hashchange', update);
      window.removeEventListener('popstate', update);
    };
  }, [pathProp]);

  const path = pathProp ?? address;
  const Access = access[path];
  if (Access) return <Access session={session} />;

  const System = system[path];
  if (System) return <System session={session} />;

  const home = landing(path);
  if (home) return home;
  if (path === '/configuration' || path === '/configuration/setup') {
    return <ConfigurationHome session={session} />;
  }

  const descriptor: ConfigDescriptor =
    descriptors.data?.[descriptorForPath(path)?.kind ?? ''] ??
    descriptorForPath(path) ??
    FALLBACK_DESCRIPTORS.setup;
  return descriptor.settings ? (
    <SettingsSection descriptor={descriptor} session={session} />
  ) : (
    <CollectionCatalogue descriptor={descriptor} session={session} />
  );
}

export default function ConfigurationAccessSystem({ path, session }: Lane2Props) {
  return <Lane2Route path={path} session={session} />;
}
