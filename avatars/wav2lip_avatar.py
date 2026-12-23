###############################################################################
#  Copyright (C) 2024 LiveTalking@lipku https://github.com/lipku/LiveTalking
#  email: lipku@foxmail.com
# 
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at
#  
#       http://www.apache.org/licenses/LICENSE-2.0
# 
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.
###############################################################################
#
#  Wav2Lip 数字人 — 迁移自 lipreal.py + lipasr.py
#

import math
from functools import lru_cache

import torch
import numpy as np

import os
import time
import cv2
import glob
import pickle

import queue
from queue import Queue
from threading import Thread, Event
import torch.multiprocessing as mp

from avatars.audio_features.mel import MelASR
import asyncio
from av import AudioFrame, VideoFrame
from avatars.wav2lip.models import Wav2Lip
from avatars.base_avatar import BaseAvatar

from tqdm import tqdm
from utils.logger import logger
from utils.image import read_imgs, mirror_index
from utils.device import initialize_device
from registry import register

device = initialize_device()
logger.info('Using {} for inference.'.format(device))

def _load(checkpoint_path):
    if device == 'cuda':
        checkpoint = torch.load(checkpoint_path)
    else:
        checkpoint = torch.load(checkpoint_path,
                                map_location=lambda storage, loc: storage)
    return checkpoint

def load_model(path):
    model = Wav2Lip()
    logger.info("Load checkpoint from: {}".format(path))
    checkpoint = _load(path)
    s = checkpoint["state_dict"]
    new_s = {}
    for k, v in s.items():
        new_s[k.replace('module.', '')] = v
    model.load_state_dict(new_s)

    model = model.to(device)
    return model.eval()

def load_avatar(avatar_id):
    avatar_path = f"./data/avatars/{avatar_id}"
    # 编排下发并校验过的素材包落在缓存目录；本地预置包优先。
    if not os.path.isdir(os.path.join(avatar_path, "full_imgs")):
        cached = os.path.join("./data/cache/avatars", avatar_id)
        if os.path.isdir(os.path.join(cached, "full_imgs")):
            avatar_path = cached
    full_imgs_path = f"{avatar_path}/full_imgs" 
    face_imgs_path = f"{avatar_path}/face_imgs" 
    coords_path = f"{avatar_path}/coords.pkl"
    
    with open(coords_path, 'rb') as f:
        coord_list_cycle = pickle.load(f)
    frame_list_cycle = None
    input_img_list = glob.glob(os.path.join(full_imgs_path, '*.[jpJP][pnPN]*[gG]'))
    input_img_list = sorted(input_img_list, key=lambda x: int(os.path.splitext(os.path.basename(x))[0]))
    frame_list_cycle = read_imgs(input_img_list)
    input_face_list = glob.glob(os.path.join(face_imgs_path, '*.[jpJP][pnPN]*[gG]'))
    input_face_list = sorted(input_face_list, key=lambda x: int(os.path.splitext(os.path.basename(x))[0]))
    face_list_cycle = read_imgs(input_face_list)
    total_bytes = sum(getattr(f, 'nbytes', 0) for f in frame_list_cycle) + \
        sum(getattr(f, 'nbytes', 0) for f in face_list_cycle)
    logger.info('avatar %s loaded: %d full frames %s, %.0f MB in memory',
                avatar_id, len(frame_list_cycle),
                frame_list_cycle[0].shape if frame_list_cycle else None,
                total_bytes / (1024 * 1024))

    return frame_list_cycle,face_list_cycle,coord_list_cycle

# 多店共享同一套动作包时只加载一份帧到内存；高清素材很占内存（1080×1920
# 约 6.2MB/帧），默认缓存 4 套，可用 LIVE_AVATAR_CACHE 调整。
_AVATAR_CACHE_SIZE = max(1, int(os.environ.get('LIVE_AVATAR_CACHE', '4')))

@lru_cache(maxsize=_AVATAR_CACHE_SIZE)
def load_action_avatar(avatar_id):
    """多个店铺会话共用同一套动作包时只加载一份帧到内存（帧数据只读复用）。"""
    return load_avatar(avatar_id)

@torch.no_grad()
def warm_up(batch_size,model,modelres):
    # 预热函数
    logger.info('warmup model...')
    img_batch = torch.ones(batch_size, 6, modelres, modelres).to(device)
    mel_batch = torch.ones(batch_size, 1, 80, 16).to(device)
    model(mel_batch, img_batch)

def _smoothstep(values):
    values = np.clip(values, 0.0, 1.0)
    return values * values * (3.0 - 2.0 * values)


@lru_cache(maxsize=32)
def _lip_blend_mask(height, width):
    # Keep the source detail around the eyes and at all crop edges. Give
    # the lower central face full weight so the source lips do not ghost.
    y = np.linspace(0, 1, height, dtype=np.float32)
    x = np.linspace(0, 1, width, dtype=np.float32)
    horizontal = _smoothstep(np.minimum(x, 1.0 - x) / 0.15)
    vertical = _smoothstep((y - 0.35) / 0.20) * _smoothstep((1.0 - y) / 0.14)
    mask = (vertical[:, None] * horizontal[None, :])[..., None]
    mask.setflags(write=False)
    return mask


def _blend_lip_patch(source, generated):
    alpha = _lip_blend_mask(*source.shape[:2])
    mixed = generated.astype(np.float32) - source
    mixed *= alpha
    mixed += source
    return np.rint(mixed, out=mixed).astype(np.uint8)


@register("avatar", "wav2lip")
class LipReal(BaseAvatar):
    @torch.no_grad()
    def __init__(self, opt, model, avatar):
        super().__init__(opt)

        #self.fps = opt.fps # 20 ms per frame
        
        # self.batch_size = opt.batch_size
        # self.idx = 0
        # self.res_frame_queue = Queue(self.batch_size*2)
        self.model = model
        self.soft_lip_blend = os.environ.get('WAV2LIP_SOFT_BLEND', '0') == '1'

        self.frame_list_cycle,self.face_list_cycle,self.coord_list_cycle = avatar

        self.product_frames = None
        self.product_bounds = None
        self.lower_start = 0
        # 动作包来源优先级：每店会话配置 opt.action_pack > 进程环境变量（单店兼容）。
        if hasattr(self.opt, 'action_pack'):
            pack = self.opt.action_pack
            if isinstance(pack, dict) and pack.get('avatar'):
                action_avatar = pack['avatar']
                bounds_raw = pack.get('bounds')
                if isinstance(bounds_raw, (list, tuple)):
                    bounds_raw = ','.join(str(x) for x in bounds_raw)
                lower_raw = pack.get('lower_start')
                step_raw = pack.get('step')
            else:
                action_avatar = None
                bounds_raw, lower_raw, step_raw = '', None, None
        else:
            env_avatar = os.environ.get('PRODUCT1_VERIFIED_ACTION_AVATAR')
            if (env_avatar and env_avatar == os.environ.get('PRODUCT_ACTION_AVATAR')
                    and env_avatar != 'wav2lip_product1_action'):
                action_avatar = env_avatar
            else:
                action_avatar = None
            bounds_raw = os.environ.get('PRODUCT1_ACTION_BOUNDS', '')
            lower_raw = os.environ.get('PRODUCT1_ACTION_LOWER_START')
            step_raw = os.environ.get('PRODUCT_ACTION_STEP')

        if action_avatar:
            self.product_frames = load_action_avatar(action_avatar)
            sizes = tuple(map(len, self.product_frames))
            if len(set(sizes)) != 1 or not sizes[0]:
                raise ValueError(f'Invalid product action frame counts: {sizes}')
            try:
                start, hold_start, hold_end, end = map(int, str(bounds_raw).split(','))
            except ValueError:
                raise ValueError('Set action_pack.bounds=start,hold_start,hold_end,end') from None
            if not 0 <= start < hold_start < hold_end < end < sizes[0]:
                raise ValueError('Product action bounds must increase and fit the action frames')
            self.product_bounds = start, hold_start, hold_end, end
            # 放下动作的固定起点帧：持握往返结束后，放下从这一帧开始播到 end，
            # 避免从持握区间任意位置一路走回去导致放下时长时快时慢。
            try:
                self.lower_start = int(lower_raw) if lower_raw is not None else hold_end
            except (TypeError, ValueError):
                self.lower_start = hold_end
            if not hold_end <= self.lower_start < end:
                raise ValueError('action_pack.lower_start must be within [hold_end, end)')
            if self.product_frames[0][0].shape != self.frame_list_cycle[0].shape:
                raise ValueError('Product action and main avatar video sizes must match')
            if self.product_frames[1][0].shape != self.face_list_cycle[0].shape:
                raise ValueError('Product action and main avatar face sizes must match')
            logger.info('session=%s action pack loaded: %s bounds=%s lower_start=%s',
                        self.sessionid, action_avatar, self.product_bounds, self.lower_start)
        self.product_pos = 0
        self.product_phase = None
        self.product_direction = 1
        self.product_request = None
        # 静音期间动作帧按输出帧率（25fps）实时推进：step=1 即保持素材原始速度，
        # 避免加速跳帧造成的手部抖动；端点钳制保证仍落在拿稳/放下的真实帧上。
        try:
            self.action_step = max(1, int(step_raw if step_raw is not None else 1))
        except (TypeError, ValueError):
            self.action_step = 1
        # 切镜时（待机↔动作、持握↔放下、放下↔待机）在输出端做几帧交叉淡化，
        # 消除两段素材姿态不完全一致带来的瞬时跳变。
        try:
            self.xfade_frames = max(0, int(os.environ.get('PRODUCT_XFADE_FRAMES', '5')))
        except (TypeError, ValueError):
            self.xfade_frames = 5
        self.asr = MelASR(opt,self)
        self.asr.warm_up()

    def frame_indices(self, index, length, audio_frames):
        selected = super().frame_indices(index, length, audio_frames)
        if self.product_frames is None:
            return selected
        start, hold_start, hold_end, end = self.product_bounds
        for i in range(self.batch_size):
            pair = audio_frames[i*2:i*2+2]
            for frame in pair:
                event = frame.userdata or {}
                action = event.get('product_action')
                if not action:
                    continue
                frame.userdata = {}
                request_id = event['request_id']
                if action == 'lift' and self.product_phase is None:
                    # 待机→动作：从拿取起点帧开始，交叉淡化衔接待机姿态
                    self.product_pos = start
                    self.product_direction = 1
                    self.product_phase = 'lift'
                elif action == 'lower' and self.product_phase == 'hold':
                    # 持握→放下：直接切到固定的起放帧，交叉淡化掉持握往返的位置差异
                    self.product_pos = self.lower_start
                    self.product_phase = 'lower'
                elif (action, self.product_phase) in (('lift', 'hold'), ('lower', None)):
                    frame.userdata = {'status': 'action_done', 'request_id': request_id}
                    continue
                else:
                    frame.userdata = {'status': 'action_error', 'request_id': request_id}
                    continue
                self.product_request = request_id
                if self.xfade_frames:
                    other = next((fr for fr in pair if fr is not frame and not fr.userdata), None)
                    if other is not None:
                        other.userdata = {'xfade': self.xfade_frames}
            if self.product_phase is None:
                continue
            pos = self.product_pos
            selected[i] = length + pos
            if ((self.product_phase == 'lift' and pos == hold_start)
                    or (self.product_phase == 'lower' and pos == end)):
                # Emit on the audio paired with the actual target video frame.
                marker = next((frame for frame in reversed(pair) if not frame.userdata), None)
                if marker is not None:
                    done = {'status': 'action_done', 'request_id': self.product_request}
                    if self.product_phase == 'lower' and self.xfade_frames:
                        # 放下结束回到待机：淡化回待机姿态，避免站姿位置跳变
                        done['xfade'] = self.xfade_frames
                    marker.userdata = done
                    self.product_request = None
                    self.product_phase = 'hold' if self.product_phase == 'lift' else None
                elif self.product_phase != 'hold':
                    continue  # Keep this endpoint until a notification slot is free.
            if self.product_phase == 'hold':
                if pos >= hold_end:
                    self.product_direction = -1
                elif pos <= hold_start:
                    self.product_direction = 1
                self.product_pos += self.product_direction
            elif self.product_phase == 'lift':
                # 钳制到拿稳帧，避免加速步长越过 hold_start 导致端点触发不到
                self.product_pos = min(pos + self.action_step, hold_start)
            elif self.product_phase == 'lower':
                self.product_pos = min(pos + self.action_step, end)
        return selected

    def _frame_data(self, idx, track):
        base = (self.frame_list_cycle, self.face_list_cycle, self.coord_list_cycle)
        length = len(self.frame_list_cycle)
        return base[track][idx] if idx < length else self.product_frames[track][idx - length]

    def get_source_frame(self, idx):
        return self._frame_data(idx, 0)

    def inference_batch(self, index, audiofeat_batch):
        selected = [mirror_index(len(self.face_list_cycle), index + i) for i in range(self.batch_size)]
        return self.infer_selected_frames(index, audiofeat_batch, selected)

    def infer_selected_frames(self, index, audiofeat_batch, frame_indices):
        img_batch = [self._frame_data(idx, 1) for idx in frame_indices]
        face = img_batch[0]
        img_batch, audiofeat_batch = np.asarray(img_batch), np.asarray(audiofeat_batch)

        img_masked = img_batch.copy()
        img_masked[:, face.shape[0]//2:] = 0

        img_batch = np.concatenate((img_masked, img_batch), axis=3) / 255.
        audiofeat_batch = np.reshape(audiofeat_batch, [len(audiofeat_batch), audiofeat_batch.shape[1], audiofeat_batch.shape[2], 1])
        
        img_batch = torch.FloatTensor(np.transpose(img_batch, (0, 3, 1, 2))).to(device)
        audiofeat_batch = torch.FloatTensor(np.transpose(audiofeat_batch, (0, 3, 1, 2))).to(device)

        with torch.no_grad():
            pred = self.model(audiofeat_batch, img_batch)
        pred = pred.cpu().numpy().transpose(0, 2, 3, 1) * 255.
        return pred

    def paste_back_frame(self,pred_frame,idx:int):
        bbox = self._frame_data(idx, 2)
        combine_frame = self.get_source_frame(idx).copy()
        y1, y2, x1, x2 = bbox
        res_frame = cv2.resize(pred_frame.astype(np.uint8),(x2-x1,y2-y1))
        roi = combine_frame[y1:y2, x1:x2]
        if self.soft_lip_blend:
            roi[:] = _blend_lip_patch(roi, res_frame)
        else:
            roi[:] = res_frame
        return combine_frame

