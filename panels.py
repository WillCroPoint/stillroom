"""Shared, dependency-free panel specifications."""


class PanelSpec:
    def __init__(self, key, label, short_label, width, height, bin_size, file_tag='s6'):
        self.key = key
        self.label = label
        self.short_label = short_label
        self.width = width
        self.height = height
        self.bin_size = bin_size
        self.file_tag = file_tag

    @property
    def suffix(self):
        return f'_{self.width}x{self.height}_{self.file_tag}.bin'


PANELS = {
    '133': PanelSpec('133', 'Spectra 6 13.3" / EL133UF1', '13.3″', 1200, 1600, 960000),
    '315': PanelSpec('315', 'Spectra 6 31.5" / EL315', '31.5″', 1440, 2560, 2304000),
}
DEFAULT_PANEL = '133'


def panels_for_bin_size(size):
    """Return every panel whose raw .bin byte length equals size."""
    return [panel for panel in PANELS.values() if panel.bin_size == size]


def panel_options():
    """Serializable panel catalogue for the local studio API."""
    return {
        key: {
            'label': panel.label,
            'short_label': panel.short_label,
            'width': panel.width,
            'height': panel.height,
            'bin_size': panel.bin_size,
        }
        for key, panel in PANELS.items()
    }
