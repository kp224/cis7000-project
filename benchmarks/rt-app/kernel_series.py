"""Kernel release and boot-entry names for paired experiments."""
SERIES = ('6.6', '6.12')


def kernel_release(series, variant):
    if series not in SERIES or variant not in ('eevdf', 'cfs'):
        raise ValueError('Unsupported kernel series or variant')
    return f'{series}.0-cis7000-{variant}'


def kernels(series):
    return {kernel_release(series, variant) for variant in ('eevdf', 'cfs')}


def grub_entry(series, variant):
    kernel_release(series, variant)
    return 'cis7000-' + variant + ('-6.12' if series == '6.12' else '')
