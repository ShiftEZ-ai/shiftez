import { Separator as BaseSeparator } from '@base-ui/react/separator'
import { cx } from './utils'
export function Separator({ orientation = 'horizontal' }: { orientation?: 'horizontal' | 'vertical' }) { return <BaseSeparator orientation={orientation} className={cx('v2-separator', `v2-separator-${orientation}`)} /> }
