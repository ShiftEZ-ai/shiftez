import type React from 'react'
import { Checkbox as BaseCheckbox } from '@base-ui/react/checkbox'
import { cx } from './utils'
export function Checkbox({ label, className, ...props }: React.ComponentPropsWithoutRef<typeof BaseCheckbox.Root> & { label?: React.ReactNode }) { return <label className={cx('v2-check', typeof className === 'string' ? className : undefined)}><BaseCheckbox.Root {...props} className="v2-checkbox-root"><BaseCheckbox.Indicator>✓</BaseCheckbox.Indicator></BaseCheckbox.Root>{label ? <span>{label}</span> : null}</label> }
