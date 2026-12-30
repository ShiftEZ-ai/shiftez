import type React from 'react'
import { Switch as BaseSwitch } from '@base-ui/react/switch'
import { cx } from './utils'
export function Switch({ label, className, ...props }: React.ComponentPropsWithoutRef<typeof BaseSwitch.Root> & { label?: React.ReactNode }) { return <label className={cx('v2-switch', typeof className === 'string' ? className : undefined)}><BaseSwitch.Root {...props} className="v2-switch-root"><BaseSwitch.Thumb className="v2-switch-thumb" /></BaseSwitch.Root>{label ? <span>{label}</span> : null}</label> }
