import { useState } from 'react'
import { can, switchToClassic, useSession, type ClassicImport, type Session } from '../../core/auth/session'
import { t } from '../../core/i18n'
import { useAccessExpired } from '../../core/live/events'
import { Button, Dialog } from '../primitives'

type Area = 'requests' | 'rotations' | 'bulk'
const imports = {
  requests: { label: 'excelRequests', hint: 'excelRequestHint' },
  availability: { label: 'excelLeaveChanges', hint: 'excelLeaveHint' },
  rotations: { label: 'excelRotations', hint: 'excelMappings' },
  bulk: { label: 'excelOtherLists', hint: 'excelOtherHint' },
} satisfies Record<ClassicImport, { label: string; hint: string }>

function destinations(session: Session, area: Area) {
  const choices: ClassicImport[] = []
  if (area !== 'rotations' && can(session, 'request.create') &&
    (session.roles?.includes('coordinator') || (session.personId && session.roles?.includes('staff')))) {
    choices.push('requests')
  }
  if (can(session, 'catalogue.read') && can(session, 'bulk.apply')) {
    if (area !== 'rotations' && can(session, 'availability.import')) choices.push('availability')
    if (area !== 'requests' && can(session, 'catalogue.programmes')) choices.push('rotations')
    if (area === 'bulk' && choices.some(choice => choice !== 'requests')) choices.push('bulk')
  }
  return choices
}

export function ExcelImport({ area, dirty = false }: { area: Area; dirty?: boolean }) {
  const { session } = useSession()
  if (!session || session.phone || session.billingOnly || session.supportMode) return null
  const choices = destinations(session, area)
  if (!choices.length) return null
  const scope = [session.orgId, session.deptId, session.id, session.personId, area, choices]
  return <ImportChoice key={JSON.stringify(scope)} choices={choices} dirty={dirty} />
}

function ImportChoice({ choices, dirty }: { choices: ClassicImport[]; dirty: boolean }) {
  const [open, setOpen] = useState(false)
  const [choice, setChoice] = useState(choices[0])
  const [busy, setBusy] = useState(false)
  const [failed, setFailed] = useState(false)
  const expired = useAccessExpired()

  async function confirm() {
    setBusy(true)
    setFailed(false)
    try {
      await switchToClassic({ excel: choice })
    } catch {
      setFailed(true)
      setBusy(false)
    }
  }

  if (expired) return <p role="alert">{t('excelAccessExpired')}</p>
  return <>
    <Button variant="secondary" aria-haspopup="dialog" disabled={dirty} disabledWhy={t('excelDirty')}
      onClick={() => { setOpen(true); setFailed(false) }}>{t('excelImports')}</Button>
    <Dialog open={open} onOpenChange={busy ? undefined : setOpen} title={t('excelImports')} className="v2-excel">
      <div className="mt-4 grid gap-4">
        {choices.length === 1 ? <strong>{t(imports[choice].label)}</strong> : <label>
          {t('excelImportList')}
          <select className="v2-input mt-1" disabled={busy} value={choice} onChange={event => {
            const next = choices.find(key => key === event.target.value)
            if (next) setChoice(next)
          }}>
            {choices.map(key => <option key={key} value={key}>{t(imports[key].label)}</option>)}
          </select>
        </label>}
        <p>{t('excelSwitchHint')}</p>
        <p className="text-sm text-muted" aria-live="polite">
          {t(imports[choice].hint)}
        </p>
        {failed && <p role="alert">{t('excelSwitchFailed')}</p>}
        <div className="flex flex-wrap justify-end gap-2">
          <Button disabled={busy} onClick={() => setOpen(false)}>{t('rotaClose')}</Button>
          <Button variant="primary" busy={busy} disabled={dirty} disabledWhy={t('excelDirty')}
            onClick={() => void confirm()}>{t('excelImportSwitch')}</Button>
        </div>
      </div>
    </Dialog>
  </>
}
