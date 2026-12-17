# SPDX-License-Identifier: GPL-2.0-or-later

PLUGIN_ID = "railroader_track_builder"
PLUGIN_NAME = "Railroader Track Builder"
VERSION = "1.0.1"


def classFactory(iface):
    from .plugin import TrackBuilder

    return TrackBuilder(iface)
