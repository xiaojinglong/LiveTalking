import os
import cv2
from torch.utils.model_zoo import load_url

from ..core import FaceDetector

from .net_s3fd import s3fd
from .bbox import *
from .detect import *

models_urls = {
    's3fd': 'https://www.adrianbulat.com/downloads/python-fan/s3fd-619a316812.pth',
}


def _resolve_s3fd_path():
    env = os.environ.get('LIVE_S3FD_MODEL', '').strip()
    if env and os.path.isfile(env):
        return env
    here = os.path.dirname(os.path.abspath(__file__))
    project_root = os.path.abspath(os.path.join(here, '..', '..', '..', '..', '..'))
    for cand in (
        os.path.join(project_root, 'models', 's3fd.pth'),
        os.path.join(here, 's3fd.pth'),
    ):
        if os.path.isfile(cand):
            return cand
    return None


class SFDDetector(FaceDetector):
    def __init__(self, device, path_to_detector=None, verbose=False):
        super(SFDDetector, self).__init__(device, verbose)

        # 权重查找顺序：显式路径 > 环境变量 > 项目 models/s3fd.pth > 同目录 > 联网下载
        # 部署脚本（tools/fetch_models.py）会把 s3fd.pth 预置到 models/ 并校验 sha256，
        # 正常情况下不会触发在线下载。
        path_to_detector = path_to_detector or _resolve_s3fd_path()
        if not path_to_detector or not os.path.isfile(path_to_detector):
            print('[sfd] WARNING: s3fd.pth not found, downloading from network: ' + models_urls['s3fd'])
            model_weights = load_url(models_urls['s3fd'])
        else:
            try:
                model_weights = torch.load(path_to_detector, map_location='cpu', weights_only=True)
            except TypeError:
                model_weights = torch.load(path_to_detector, map_location='cpu')

        self.face_detector = s3fd()
        self.face_detector.load_state_dict(model_weights)
        self.face_detector.to(device)
        self.face_detector.eval()

    def detect_from_image(self, tensor_or_path):
        image = self.tensor_or_path_to_ndarray(tensor_or_path)

        bboxlist = detect(self.face_detector, image, device=self.device)
        keep = nms(bboxlist, 0.3)
        bboxlist = bboxlist[keep, :]
        bboxlist = [x for x in bboxlist if x[-1] > 0.5]

        return bboxlist

    def detect_from_batch(self, images):
        bboxlists = batch_detect(self.face_detector, images, device=self.device)
        keeps = [nms(bboxlists[:, i, :], 0.3) for i in range(bboxlists.shape[1])]
        bboxlists = [bboxlists[keep, i, :] for i, keep in enumerate(keeps)]
        bboxlists = [[x for x in bboxlist if x[-1] > 0.5] for bboxlist in bboxlists]

        return bboxlists

    @property
    def reference_scale(self):
        return 195

    @property
    def reference_x_shift(self):
        return 0

    @property
    def reference_y_shift(self):
        return 0
