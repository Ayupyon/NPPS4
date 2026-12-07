from ..config import config

if not config.is_script_mode():
    from . import achievement
    from . import ad
    from . import album
    from . import announce
    from . import award
    from . import background
    from . import banner
    from . import battle
    from . import challenge
    from . import common
    from . import costume
    from . import download
    from . import duty
    from . import effort
    from . import event
    from ..system.medley import catalog as medley_catalog

    if medley_catalog.PACKAGES:
        from . import festival
        from . import mf_candidate
    from . import eventscenario
    from . import exchange
    from . import friend
    from . import gdpr
    from . import greet
    from . import handover
    from . import item
    from . import lbonus
    from . import live
    from . import liveicon
    from . import livese
    from . import login
    from . import marathon
    from . import multiunit
    from . import museum
    from . import navigation
    from . import notice
    from . import payment
    from . import personalnotice
    from . import profile
    from . import ranking
    from . import reward
    from . import rlive
    from . import scenario
    from . import secretbox
    from . import stamp
    from . import subscenario
    from . import tos
    from . import tutorial
    from . import unit
    from . import user
    from .. import sif2export  # HACK
