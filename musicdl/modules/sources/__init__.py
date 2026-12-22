'''initialize (trimmed: mainland sources for song-keeper)'''
from .qq import QQMusicClient
from .kuwo import KuwoMusicClient
from .migu import MiguMusicClient
from .netease import NeteaseMusicClient
from .kugou import KugouMusicClient
from .qianqian import QianqianMusicClient
from .fivesing import FiveSingMusicClient
from .joox import JooxMusicClient
from .base import BaseMusicClient, BaseMusicClientKwargs
from ..utils import BaseModuleBuilder


'''MusicClientBuilder'''
class MusicClientBuilder(BaseModuleBuilder):
    REGISTERED_MODULES = {
        'QQMusicClient'      : QQMusicClient,
        'NeteaseMusicClient' : NeteaseMusicClient,
        'MiguMusicClient'    : MiguMusicClient,
        'KuwoMusicClient'    : KuwoMusicClient,
        'KugouMusicClient'  : KugouMusicClient,
        'QianqianMusicClient': QianqianMusicClient,
        'FiveSingMusicClient': FiveSingMusicClient,
        'JooxMusicClient'    : JooxMusicClient,
    }


'''BuildMusicClient'''
BuildMusicClient = MusicClientBuilder().build
