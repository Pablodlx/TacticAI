"""
Batch Processor
===============

Procesamiento de micro-batches de frames.
Orquesta el pipeline completo: detección, tracking, clasificación, posesión.
"""

import cv2
import numpy as np
import torch
from typing import List, Dict, Any, Tuple, Optional
from dataclasses import dataclass
from ultralytics import YOLO

# Imports de módulos existentes
from modules.reid_tracker import ReIDTracker
from modules.team_classifier_v2 import TeamClassifierV2
from modules.possession_tracker_v2 import PossessionTrackerV2
from modules.match_state import MatchState, TrackerState, TeamClassifierState, PossessionState
from modules.match_alert_system import MatchAlertSystem

# Imports de módulos de calibración y tracking espacial
from modules.field_keypoints_yolo import FieldKeypointsYOLO
from modules.field_model_keypoints import FieldModel as FieldModelKeypoints
from modules.field_calibrator_keypoints import FieldCalibratorKeypoints
from modules.field_model import FieldModel, FieldDimensions, ZoneModel
from modules.spatial_possession_tracker import SpatialPossessionTracker

# Sistema de heatmaps con resolución de flip
from modules.field_heatmap_system import (
    FIELD_POINTS,
    FIELD_LENGTH,
    FIELD_WIDTH,
    HeatmapAccumulator,
    estimate_homography_with_flip_resolution,
    project_points,
    project_points_by_triangulation,
    project_points_with_fallback
)

# Optical flow (NEW)
from modules.optical_flow_tracker import OpticalFlowTracker, CameraMotionDetector
from modules.position_smoother import KalmanFilterPositionSmoother, TrajectoryValidator
from modules.ball_tracker import BallTracker
from modules.camera_motion import CameraMotionEstimator, compose_homography_with_motion
from modules.pitch_filter import SidelinePitchFilter
from modules.tiled_inference import predict_batch_with_tiling


def distance_ball_to_player_feet(ball_center: np.ndarray, player_bbox: np.ndarray) -> float:
    """Distancia euclidiana del balón a la zona inferior (60% bajo: piernas/botas) del bbox.

    A diferencia de medir al centro del cuerpo, funciona tanto en planos cercanos
    de iPad (donde los pies están muy lejos del torso) como en planos abiertos de Veo.
    """
    bx, by = float(ball_center[0]), float(ball_center[1])
    x1, y1, x2, y2 = float(player_bbox[0]), float(player_bbox[1]), float(player_bbox[2]), float(player_bbox[3])
    h = max(1.0, y2 - y1)
    x_clamped = float(np.clip(bx, x1, x2))
    y_clamped = float(np.clip(by, y1 + 0.4 * h, y2))
    return float(np.hypot(bx - x_clamped, by - y_clamped))

# Jerarquía de prioridad de keypoints (mayor = más fiable)
# Basada en las 15 clases del modelo field_kp_merged_fast
KEYPOINT_PRIORITY = {
    # Intersecciones de línea central (prioridad máxima)
    'midline_top_intersection': 100,
    'midline_bottom_intersection': 100,
    
    # Círculo central (muy fiables)
    'halfcircle_top': 95,
    'halfcircle_bottom': 95,
    
    # Intersecciones arco-área (arcos de penalti)
    'top_arc_area_intersection': 90,
    'bottom_arc_area_intersection': 90,
    
    # Área grande (big box) - partes internas
    'bigarea_top_inner': 80,
    'bigarea_bottom_inner': 80,
    
    # Área grande (big box) - partes externas
    'bigarea_top_outter': 75,
    'bigarea_bottom_outter': 75,
    
    # Área pequeña (small box) - partes internas
    'smallarea_top_inner': 70,
    'smallarea_bottom_inner': 70,
    
    # Área pequeña (small box) - partes externas
    'smallarea_top_outter': 65,
    'smallarea_bottom_outter': 65,
    
    # Esquinas (menor prioridad por oclusión frecuente)
    'corner': 40,
}

# Filtro anti-outliers para heatmap:
# descartamos proyecciones muy pegadas a líneas de fondo/porterías,
# donde suelen aparecer errores de homografía.
HEATMAP_GOAL_LINE_MARGIN_M = 2.0
HEATMAP_KEYPOINT_EXCLUSION_RADIUS_M = 1.2


@dataclass
class ChunkOutput:
    """
    Salida del procesamiento de un chunk.
    
    Contiene todos los resultados que se pueden persistir o servir via API.
    """
    batch_idx: int
    start_frame: int
    end_frame: int
    
    # Detecciones por frame
    detections_by_frame: Dict[int, Dict[str, Any]]
    
    # Posiciones de jugadores (para heatmaps, trayectorias)
    player_positions: List[Dict[str, Any]]
    
    # Eventos detectados (pases, cambios de posesión)
    events: List[Dict[str, Any]]
    
    # Estadísticas del chunk
    chunk_stats: Dict[str, Any]
    
    # Timestamp de procesamiento
    processing_time_ms: float


class BatchProcessor:
    """
    Procesador de micro-batches.
    
    Recibe un chunk de frames y el estado actual, ejecuta el pipeline completo
    y retorna el estado actualizado + outputs del chunk.
    """
    
    def __init__(
        self,
        model_path: str = "weights/best.pt",
        preloaded_model=None,
        device: str = "cuda" if torch.cuda.is_available() else "cpu",
        conf_threshold: float = 0.3,
        # El balón usa un umbral más bajo: es pequeño y YOLO le asigna poca
        # confianza (sobre todo en vídeo amateur). El BallTracker filtra los
        # falsos positivos que esto introduce.
        ball_conf_threshold: float = 0.12,
        iou_threshold: float = 0.45,
        imgsz: int = 640,
        # Detector dedicado de balón (opcional): modelo de 1 clase entrenado a
        # mayor resolución (scripts/train_ball_detector.py). Aporta candidatos
        # adicionales al BallTracker; el pipeline funciona igual sin él.
        ball_model_path: Optional[str] = "weights/ball_detector.pt",
        ball_imgsz: int = 1280,
        # Ejecutar el detector dedicado 1 de cada N frames: el BallTracker
        # cubre los intermedios con candidatos del modelo principal y
        # predicción de Kalman. stride=2 ≈ mitad de coste, pérdida mínima.
        ball_frame_stride: int = 2,
        # Parámetros del tracker
        max_age: int = 30,
        max_lost_time: float = 120.0,
        # Parámetros del team classifier
        kmeans_min_tracks: int = 10,
        vote_history: int = 4,
        use_L: bool = True,
        L_weight: float = 0.5,
        # Parámetros de posesión
        possession_distance: float = 50.0,
        # Parámetros de calibración espacial
        enable_spatial_tracking: bool = True,
        zone_partition_type: str = 'thirds_lanes',
        zone_nx: int = 6,
        zone_ny: int = 4,
        enable_heatmaps: bool = True,
        heatmap_resolution: Tuple[int, int] = (50, 34),
        # Optimización: Optical Flow denso deshabilitado por defecto (toma 390ms/frame)
        enable_optical_flow: bool = False,
        attack_direction_manager: Optional[Any] = None,
        # Fase 1 y 2: robustez multi-cámara, ByteTrack, FP16 y GMC disperso (~2ms/frame)
        low_conf_threshold: float = 0.15,
        use_half: Optional[bool] = None,
        auto_imgsz: bool = False,
        enable_gmc: bool = True,
        use_reid_backbone: bool = True,
        enable_pitch_filter: bool = True,
        enable_tiling: bool = False,
    ):
        """
        Inicializa el procesador de batches.
        
        Args:
            model_path: Ruta al modelo YOLO
            device: 'cuda' o 'cpu'
            conf_threshold: Umbral de confianza para detecciones
            iou_threshold: Umbral IoU para NMS
            imgsz: Tamaño de imagen para inferencia
            ... (resto de parámetros del pipeline)
        """
        
        self.device = device
        self.conf_threshold = conf_threshold
        self.low_conf_threshold = min(low_conf_threshold, conf_threshold)
        self.ball_conf_threshold = min(ball_conf_threshold, conf_threshold)
        self.iou_threshold = iou_threshold
        self.imgsz = imgsz
        if use_half is None:
            self.use_half = str(device).startswith("cuda") and torch.cuda.is_available()
        else:
            self.use_half = bool(use_half)
        self.auto_imgsz = auto_imgsz
        self.enable_gmc = enable_gmc
        self.use_reid_backbone = use_reid_backbone
        self.enable_pitch_filter = enable_pitch_filter
        self.enable_tiling = enable_tiling
        self.pitch_filter: Optional[SidelinePitchFilter] = None
        
        # Cargar modelo YOLO (reutilizar si viene pre-cargado)
        if preloaded_model is not None:
            self.model = preloaded_model
        else:
            print(f"Cargando modelo YOLO desde {model_path}...")
            self.model = YOLO(model_path)
        self.model.to(device)

        # Detector dedicado de balón (opcional, 1 clase, alta resolución)
        self.ball_model = None
        self.ball_imgsz = ball_imgsz
        self.ball_frame_stride = max(1, ball_frame_stride)
        if ball_model_path:
            import os
            if os.path.exists(ball_model_path):
                try:
                    self.ball_model = YOLO(ball_model_path)
                    self.ball_model.to(device)
                    print(f"✓ Detector dedicado de balón cargado: {ball_model_path} (imgsz={ball_imgsz})")
                except Exception as e:
                    print(f"⚠ No se pudo cargar el detector de balón ({e}); se usa solo el modelo principal")
            else:
                print(f"ℹ Detector de balón no encontrado en {ball_model_path}; se usa solo el modelo principal")
        
        # Parámetros guardados para reinicializar módulos
        self.tracker_params = {
            'max_age': max_age,
            'max_lost_time': max_lost_time
        }
        
        self.classifier_params = {
            'kmeans_min_tracks': kmeans_min_tracks,
            'vote_history': vote_history,
            'use_L_channel': use_L,
            'L_weight': L_weight
        }
        
        # Parámetros de calibración espacial
        self.enable_spatial_tracking = enable_spatial_tracking
        self.enable_optical_flow = enable_optical_flow
        self.spatial_params = {
            'zone_partition_type': zone_partition_type,
            'zone_nx': zone_nx,
            'zone_ny': zone_ny,
            'enable_heatmaps': enable_heatmaps,
            'heatmap_resolution': heatmap_resolution
        }
        
        # Módulos del pipeline (se inicializan por match)
        self.tracker: Optional[ReIDTracker] = None
        self.team_classifier: Optional[TeamClassifierV2] = None
        self.possession_tracker: Optional[PossessionTrackerV2] = None
        
        # Módulos de calibración espacial
        self.field_calibrator: Optional[FieldCalibratorKeypoints] = None
        self.spatial_tracker: Optional[SpatialPossessionTracker] = None

        # Módulos de optical flow y smoothing
        self.optical_flow_tracker: Optional['OpticalFlowTracker'] = None
        self.position_smoother: Optional['KalmanFilterPositionSmoother'] = None
        self.trajectory_validator: Optional['TrajectoryValidator'] = None

        # GMC disperso y homografía propagada entre frames
        self.camera_motion_estimator: Optional[CameraMotionEstimator] = None
        self._last_valid_homography: Optional[np.ndarray] = None
        self._last_valid_is_flipped: bool = False

        # Filtro robusto de balón
        self.ball_tracker: Optional['BallTracker'] = None

        # Sistema de alertas tácticas
        self.alert_system: Optional[MatchAlertSystem] = None
        self.attack_direction_manager = attack_direction_manager
        # Acumulador robusto de presencia zonal por equipo (independiente de SpatialPossessionTracker)
        self.zone_presence_counts = {
            0: np.zeros(9, dtype=np.float32),
            1: np.zeros(9, dtype=np.float32),
        }
    
    def initialize_modules(self, match_state: MatchState):
        """
        Inicializa o restaura los módulos del pipeline desde el estado.
        
        Args:
            match_state: Estado del partido (puede contener estado previo)
        """
        
        # 1. Tracker BoT-SORT / ByteTrack + ReID (GMC se calcula una sola vez en BatchProcessor)
        self.tracker = ReIDTracker(
            **self.tracker_params,
            fps=match_state.fps or 30.0,
            high_conf_thresh=self.conf_threshold,
            low_conf_thresh=self.low_conf_threshold,
            use_reid_backbone=self.use_reid_backbone,
            use_gmc=False,
        )

        # GMC disperso compartido entre tracker, balón y homografía
        self.camera_motion_estimator = CameraMotionEstimator() if self.enable_gmc else None
        self.pitch_filter = SidelinePitchFilter() if self.enable_pitch_filter else None
        self._last_valid_homography = None
        self._last_valid_is_flipped = False
        
        # Restaurar estado del tracker si existe
        if match_state.tracker_state.next_id > 0:
            self.tracker.next_track_id = match_state.tracker_state.next_id
            for track_id, track_data in match_state.tracker_state.active_tracks.items():
                pass
        
        # 2. Team Classifier
        self.team_classifier = TeamClassifierV2(**self.classifier_params)
        
        # Restaurar estado del classifier
        if match_state.team_classifier_state.is_trained:
            for player_id, team_id in match_state.team_classifier_state.player_team_map.items():
                self.team_classifier.track_team[int(player_id)] = team_id
            
            if match_state.team_classifier_state.team_colors:
                ordered_ids = sorted(match_state.team_classifier_state.team_colors.keys())
                self.team_classifier.cluster_centers = np.array(
                    [match_state.team_classifier_state.team_colors[k] for k in ordered_ids],
                    dtype=np.float32,
                )
                self.team_classifier.cluster_to_team = {i: int(k) for i, k in enumerate(ordered_ids)}
                self.team_classifier.kmeans_initialized = True
        
        # 2.5. Filtro robusto de balón
        self.ball_tracker = BallTracker(min_confidence=self.ball_conf_threshold)
        print(f"✓ Ball Tracker inicializado (conf balón ≥ {self.ball_conf_threshold:.2f}, gating + Kalman + GMC)")

        # 3. Possession Tracker
        # PossessionTrackerV2 solo necesita fps, que se pasa al llamar a update()
        self.possession_tracker = PossessionTrackerV2()
        
        # Restaurar estado de posesión
        self.possession_tracker.current_possession_team = match_state.possession_state.current_team
        self.possession_tracker.current_possession_player = match_state.possession_state.current_player
        self.possession_tracker.total_frames_by_team = match_state.possession_state.frames_by_team.copy()
        self.possession_tracker.passes_by_team = match_state.possession_state.passes_by_team.copy()
        
        # 4. Sistema de alertas tácticas
        self.alert_system = MatchAlertSystem(
            fps=match_state.fps or 30.0,
            check_interval_seconds=60.0,  # Chequear cada minuto
            min_alert_interval_seconds=10.0  # Permitir alertas cada 10 segundos
        )
        print("✓ Sistema de alertas tácticas inicializado (chequeo cada 60s)")
        
        # 4. Calibración de campo y tracking espacial
        if self.enable_spatial_tracking:
            print("✓ Inicializando calibración automática de campo (YOLO Custom)...")
            
            # Detector de keypoints con modelo YOLO custom.
            # Se prefiere el modelo refinado para baja calidad si existe
            # (entrenado con scripts/train_field_keypoints.py).
            import os
            kp_model_path = "weights/field_kp_merged_fast/weights/best.pt"
            if os.path.exists("weights/field_kp_lowq.pt"):
                kp_model_path = "weights/field_kp_lowq.pt"
                print("  ℹ Usando modelo de keypoints refinado para baja calidad")
            try:
                self.keypoints_detector = FieldKeypointsYOLO(
                    model_path=kp_model_path,
                    confidence_threshold=0.25,
                    device="cuda" if torch.cuda.is_available() else "cpu"
                )
                self.use_keypoints = True
                print("  ✓ Detector YOLO custom inicializado")
            except Exception as e:
                print(f"  ⚠ Error inicializando detector YOLO: {e}")
                self.keypoints_detector = None
                self.use_keypoints = False
            
            # Modelo de campo para keypoints
            if self.use_keypoints:
                self.field_model_keypoints = FieldModelKeypoints(
                    field_length=105.0,
                    field_width=68.0,
                    use_normalized=False
                )
                self.field_calibrator_keypoints = FieldCalibratorKeypoints(
                    field_model=self.field_model_keypoints,
                    min_keypoints=4,
                    ransac_threshold=5.0,
                    confidence=0.99
                )
            else:
                self.field_calibrator_keypoints = None
            
            # FieldModel básico para ZoneModel
            field_dims = FieldDimensions(length=105.0, width=68.0)
            basic_field_model = FieldModel(dimensions=field_dims)
            
            # Inicializar modelo de zonas
            zone_model = ZoneModel(
                field_model=basic_field_model,
                partition_type=self.spatial_params['zone_partition_type'],
                nx=self.spatial_params['zone_nx'],
                ny=self.spatial_params['zone_ny']
            )
            
            # Usar el calibrador de keypoints como principal
            self.field_calibrator = self.field_calibrator_keypoints
            
            # Inicializar tracker espacial
            self.spatial_tracker = SpatialPossessionTracker(
                calibrator=self.field_calibrator,
                zone_model=zone_model,
                enable_heatmaps=self.spatial_params['enable_heatmaps'],
                heatmap_resolution=self.spatial_params['heatmap_resolution']
            )

            # NEW: Inicializar optical flow tracker
            fps = getattr(match_state, 'fps', 30.0) or 30.0

            # Optical Flow: DESHABILITADO por defecto (consume 390ms/frame)
            # Solo activar si enable_optical_flow=True
            if self.enable_optical_flow:
                self.optical_flow_tracker = OpticalFlowTracker(fps=fps)
                self.camera_motion_detector = CameraMotionDetector()
                print(f"  - Optical Flow Tracker: ✓ Activado (⚠ +390ms/frame)")
            else:
                self.optical_flow_tracker = None
                self.camera_motion_detector = None
                print(f"  - Optical Flow Tracker: ✗ Desactivado (para rendimiento)")

            # Kalman smoothing: Siempre habilitado (es muy rápido)
            self.position_smoother = KalmanFilterPositionSmoother()
            self.trajectory_validator = TrajectoryValidator(fps=fps)

            print(f"  - Position Smoother (Kalman Filter): ✓ Activado")
            print(f"  - Trajectory Validator: ✓ Activado")
            print(f"  - Modelo de zonas: {self.spatial_params['zone_partition_type']}")
            print(f"  - Número de zonas: {zone_model.num_zones}")
            print(f"  - Heatmaps: {'Activados' if self.spatial_params['enable_heatmaps'] else 'Desactivados'}")
            
            # Inicializar acumulador de heatmaps con resolución de flip
            heatmap_res = self.spatial_params['heatmap_resolution']
            self.heatmap_accumulator = HeatmapAccumulator(
                field_length=105.0,
                field_width=68.0,
                nx=heatmap_res[0],
                ny=heatmap_res[1]
            )
            print(f"  - Acumulador de heatmaps: {heatmap_res[0]}x{heatmap_res[1]} celdas")
        else:
            self.keypoints_detector = None
            self.field_model_keypoints = None
            self.field_calibrator = None
            self.field_calibrator_keypoints = None
            self.spatial_tracker = None
            self.heatmap_accumulator = None
            self.use_keypoints = False
    
    def save_modules_state(self, match_state: MatchState):
        """
        Guarda el estado de los módulos en MatchState.
        
        Args:
            match_state: Estado del partido a actualizar
        """
        
        # 1. Guardar estado del tracker
        match_state.tracker_state.next_id = self.tracker.next_track_id
        match_state.tracker_state.last_frame_idx = match_state.total_frames_processed
        
        # Guardar tracks activos (simplificado)
        # En producción: guardar features, bboxes, historial, etc.
        match_state.tracker_state.active_tracks = {}
        for track_id, track in self.tracker.active_tracks.items():
            match_state.tracker_state.active_tracks[track_id] = {
                'id': track_id,
                'team_id': track.team_id,
                # Más datos según necesites...
            }
        
        # 2. Guardar estado del classifier
        match_state.team_classifier_state.player_team_map = {
            int(k): int(v) for k, v in self.team_classifier.track_team.items()
        }
        
        if self.team_classifier.kmeans_initialized:
            match_state.team_classifier_state.is_trained = True
            # Guardar centros de clusters
            if self.team_classifier.cluster_centers is not None:
                centers = self.team_classifier.cluster_centers
                match_state.team_classifier_state.team_colors = {
                    i: centers[i].tolist() for i in range(len(centers))
                }
        
        # 3. Guardar estado de posesión
        match_state.possession_state.current_team = self.possession_tracker.current_possession_team
        match_state.possession_state.current_player = self.possession_tracker.current_possession_player or -1
        match_state.possession_state.frames_by_team = self.possession_tracker.total_frames_by_team.copy()
        match_state.possession_state.passes_by_team = self.possession_tracker.passes_by_team.copy()
        match_state.possession_state.last_frame_idx = match_state.total_frames_processed

        # Guardar timeline completo (start, end, team) para el gráfico de posesión
        timeline = self.possession_tracker.get_possession_timeline()
        match_state.possession_state.possession_changes = [
            {'frame': int(start), 'end_frame': int(end), 'team': int(team)}
            for start, end, team in timeline
        ]
    
    def _create_annotated_frame(self, frame: np.ndarray, tracked_objects: list, frame_idx: int, keypoints: dict = None) -> np.ndarray:
        """
        Crea un frame anotado con cajas de detección, labels y keypoints.
        
        Args:
            frame: Frame BGR
            tracked_objects: Lista de objetos detectados
            frame_idx: Número de frame
            keypoints: Diccionario de keypoints detectados {nombre: (x, y)}
            
        Returns:
            Frame anotado
        """
        import cv2
        
        # Colores por clase y equipo
        team_colors = {
            0: (0, 255, 0),      # Equipo 0: Verde
            1: (255, 0, 0),      # Equipo 1: Azul
            -1: (128, 128, 128)  # Sin equipo: Gris
        }
        class_colors = {
            'ball': (0, 255, 255),     # Amarillo
            'referee': (255, 255, 255), # Blanco
            'player': None,             # Usar color de equipo
            'goalkeeper': None          # Usar color de equipo
        }
        
        for obj in tracked_objects:
            bbox = obj['bbox']
            x1, y1, x2, y2 = map(int, bbox)
            
            # Determinar color
            class_name = obj['class_name']
            if class_name in class_colors and class_colors[class_name] is not None:
                color = class_colors[class_name]
            else:
                team_id = obj.get('team_id', -1)
                color = team_colors.get(team_id, (255, 255, 255))
            
            # Dibujar caja
            cv2.rectangle(frame, (x1, y1), (x2, y2), color, 2)
            
            # Preparar label
            track_id = obj['track_id']
            team_id = obj.get('team_id', -1)
            
            if class_name == 'ball':
                label = "BALL"
            elif class_name == 'referee':
                label = f"REF #{track_id}"
            else:
                team_label = f"T{team_id}" if team_id >= 0 else "?"
                label = f"{team_label} #{track_id}"
            
            # Dibujar label con fondo
            font = cv2.FONT_HERSHEY_SIMPLEX
            font_scale = 0.5
            thickness = 1
            (text_width, text_height), baseline = cv2.getTextSize(label, font, font_scale, thickness)
            
            cv2.rectangle(frame, (x1, y1 - text_height - 5), (x1 + text_width, y1), color, -1)
            cv2.putText(frame, label, (x1, y1 - 5), font, font_scale, (0, 0, 0), thickness)
        
        # Visualizar keypoints detectados con bounding boxes
        if keypoints:
            keypoint_box_size = 15
            
            for kp_name, (kp_x, kp_y) in keypoints.items():
                # Obtener prioridad del keypoint
                priority = KEYPOINT_PRIORITY.get(kp_name, 50)
                
                # Color según prioridad
                if priority >= 90:  # ALTA
                    kp_color = (0, 255, 255)  # Amarillo
                elif priority >= 75:  # Media-Alta
                    kp_color = (0, 200, 255)  # Naranja
                elif priority >= 65:  # Media
                    kp_color = (255, 150, 0)  # Azul claro
                else:  # Baja
                    kp_color = (180, 180, 180)  # Gris
                
                # Dibujar bounding box
                x1 = int(kp_x - keypoint_box_size)
                y1 = int(kp_y - keypoint_box_size)
                x2 = int(kp_x + keypoint_box_size)
                y2 = int(kp_y + keypoint_box_size)
                
                cv2.rectangle(frame, (x1, y1), (x2, y2), kp_color, 2)
                
                # Label del keypoint
                kp_label = kp_name.replace('_', ' ').title()
                if len(kp_label) > 20:
                    parts = kp_label.split()
                    if len(parts) > 2:
                        kp_label = f"{parts[0][0]}{parts[1][0]}{parts[-1][:3]}"
                
                # Fondo para el texto
                label_size = cv2.getTextSize(kp_label, cv2.FONT_HERSHEY_SIMPLEX, 0.4, 1)[0]
                cv2.rectangle(frame, (x1, y1 - 18), (x1 + label_size[0] + 4, y1 - 2),
                             kp_color, -1)
                
                # Texto
                cv2.putText(frame, kp_label, (x1 + 2, y1 - 6),
                           cv2.FONT_HERSHEY_SIMPLEX, 0.4, (0, 0, 0), 1)
                
                # Punto central
                cv2.circle(frame, (int(kp_x), int(kp_y)), 3, (255, 255, 255), -1)
        
        # Añadir info del frame en la esquina
        info_text = f"Frame: {frame_idx}"
        cv2.putText(frame, info_text, (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 1, (255, 255, 255), 2)
        
        return frame

    def _is_valid_for_heatmap(self, field_pos: np.ndarray) -> bool:
        """
        Valida si una posición de campo es apta para acumular en heatmap.
        Filtra outliers cerca de las líneas de gol y puntos anclados a keypoints.
        """
        if field_pos is None:
            return False
        if np.isnan(field_pos).any():
            return False

        x, y = float(field_pos[0]), float(field_pos[1])
        if not (0.0 <= x <= FIELD_LENGTH and 0.0 <= y <= FIELD_WIDTH):
            return False

        # Rechazar puntos sospechosos en líneas de fondo/porterías
        if x <= HEATMAP_GOAL_LINE_MARGIN_M or x >= (FIELD_LENGTH - HEATMAP_GOAL_LINE_MARGIN_M):
            return False

        # Rechazar puntos sospechosos demasiado pegados a keypoints del modelo.
        # Evaluamos keypoints en orientación normal y flipped para cubrir ambos lados.
        for _, (kx, ky) in FIELD_POINTS.items():
            if np.hypot(x - kx, y - ky) <= HEATMAP_KEYPOINT_EXCLUSION_RADIUS_M:
                return False
            kx_flip = FIELD_LENGTH - kx
            if np.hypot(x - kx_flip, y - ky) <= HEATMAP_KEYPOINT_EXCLUSION_RADIUS_M:
                return False

        return True
    
    def process_chunk(
        self,
        match_state: MatchState,
        frames: List[np.ndarray],
        start_frame_idx: int,
        fps: float,
        visualize_interval: int = 15,
        send_visualization: callable = None
    ) -> Tuple[MatchState, ChunkOutput]:
        """
        Procesa un micro-batch de frames.
        
        Args:
            match_state: Estado actual del partido
            frames: Lista de frames del chunk (BGR)
            start_frame_idx: Índice global del primer frame del chunk
            fps: FPS del video
            visualize_interval: Cada cuántos frames enviar visualización
            send_visualization: Función callback para enviar frame anotado
        
        Returns:
            (match_state actualizado, outputs del chunk)
        
        Pipeline:
            1. Detección YOLO en cada frame
            2. Tracking ReID para mantener IDs
            3. Clasificación de equipos
            4. Detección de posesión y pases
            5. Generación de outputs
        """
        
        import time
        start_time = time.time()
        
        # Inicializar módulos si es la primera vez
        if self.tracker is None:
            self.initialize_modules(match_state)
        
        # Estructuras de salida
        detections_by_frame = {}
        player_positions = []
        events = []
        
        # Acumulador de posiciones PROYECTADAS para heatmap (media de posiciones de campo por batch)
        player_field_positions_accumulator = {}  # {track_id: {'team_id': int, 'field_positions': [(x,y), ...]}}
        best_homography_batch = None
        best_homography_is_flipped = False
        best_homography_num_kp = 0  # Número de keypoints de la mejor homografía
        best_frame_keypoints = None  # Keypoints del frame con mejor homografía
        
        # Inferencia YOLO por batch (FP16 y resolución adaptativa en GPU si está activo).
        # Se infiere con min(ball_conf, low_conf) para alimentar ByteTrack (etapa 2)
        # y el BallTracker con detecciones débiles.
        effective_imgsz = self.imgsz
        if self.auto_imgsz and self.use_half and frames:
            h_f, w_f = frames[0].shape[:2]
            if max(h_f, w_f) >= 1280:
                effective_imgsz = max(self.imgsz, 960)

        yolo_kwargs = {
            "conf": min(self.ball_conf_threshold, self.low_conf_threshold),
            "iou": self.iou_threshold,
            "imgsz": effective_imgsz,
            "verbose": False,
            "device": self.device,
        }
        if self.use_half:
            yolo_kwargs["half"] = True

        if self.enable_tiling:
            yolo_results = predict_batch_with_tiling(
                self.model,
                frames,
                yolo_kwargs,
                nms_iou=self.iou_threshold,
            )
        else:
            yolo_results = self.model.predict(frames, **yolo_kwargs)

        # Detector dedicado de balón: pasada adicional a mayor resolución.
        ball_results_by_idx = {}
        if self.ball_model is not None:
            ball_frame_indices = list(range(0, len(frames), self.ball_frame_stride))
            try:
                ball_kwargs = {
                    "conf": self.ball_conf_threshold,
                    "iou": self.iou_threshold,
                    "imgsz": self.ball_imgsz,
                    "verbose": False,
                    "device": self.device,
                }
                if self.use_half:
                    ball_kwargs["half"] = True
                subset_results = self.ball_model.predict(
                    [frames[j] for j in ball_frame_indices],
                    **ball_kwargs,
                )
                ball_results_by_idx = dict(zip(ball_frame_indices, subset_results))
            except Exception as e:
                print(f"⚠ Error en detector de balón (se continúa sin él): {e}")
                ball_results_by_idx = {}

        keypoint_detection_interval = 6  # Menos frecuencia; GMC propaga H en los intermedios

        # Procesar cada frame del chunk
        current_keypoints = None
        prediction_ball_field_xy = None
        prediction_cal_valid = False
        for i, frame in enumerate(frames):
            frame_idx = start_frame_idx + i
            
            # 1. DETECCIÓN YOLO
            results = yolo_results[i]
            
            # Parsear detecciones:
            # - balón >= ball_conf_threshold → ball_candidates; >= conf_threshold → boxes
            # - player/referee/goalkeeper >= low_conf_threshold → boxes (ByteTrack etapa 2)
            boxes = []
            scores = []
            cls_ids = []
            ball_candidates = []  # [(bbox, conf)] crudos para el BallTracker

            if results.boxes is not None and len(results.boxes) > 0:
                boxes_data = results.boxes.xyxy.cpu().numpy()
                scores_data = results.boxes.conf.cpu().numpy()
                cls_data = results.boxes.cls.cpu().numpy().astype(int)

                for box, score, cls_id in zip(boxes_data, scores_data, cls_data):
                    if cls_id == 1:  # ball
                        if score >= self.ball_conf_threshold:
                            ball_candidates.append((box, float(score)))
                        if score < self.conf_threshold:
                            continue
                    elif score < self.low_conf_threshold:
                        continue
                    boxes.append(box)
                    scores.append(score)
                    cls_ids.append(cls_id)

            # Candidatos del detector dedicado de balón (clase única: ball).
            bres = ball_results_by_idx.get(i)
            if bres is not None and bres.boxes is not None and len(bres.boxes) > 0:
                for bbox, bconf in zip(bres.boxes.xyxy.cpu().numpy(),
                                       bres.boxes.conf.cpu().numpy()):
                    ball_candidates.append((bbox, float(bconf)))
            
            boxes = np.array(boxes) if boxes else np.empty((0, 4))
            scores = np.array(scores) if scores else np.array([])
            cls_ids = np.array(cls_ids) if cls_ids else np.array([])

            # 1.2. FILTRO ANTI-PÚBLICO / BANQUILLOS (grabación lateral baja/grada)
            if self.pitch_filter is not None and len(boxes) > 0:
                try:
                    boxes, scores, cls_ids = self.pitch_filter.filter_detections(
                        frame,
                        boxes,
                        scores,
                        cls_ids,
                        homography=self._last_valid_homography,
                    )
                except Exception:
                    pass

            # 1.5. MOVIMIENTO GLOBAL DE CÁMARA (GMC disperso, ~2 ms/frame en CPU)
            cam_affine = None
            is_cut = False
            cam_shift = 0.0
            if self.camera_motion_estimator is not None:
                try:
                    cam_motion = self.camera_motion_estimator.estimate(
                        frame,
                        exclude_bboxes=boxes if len(boxes) > 0 else None,
                    )
                    cam_affine = cam_motion.affine_2x3 if cam_motion.valid else None
                    is_cut = bool(cam_motion.is_scene_cut)
                    cam_shift = float(cam_motion.translation_px)
                except Exception:
                    cam_affine = None
                    is_cut = False
                    cam_shift = 0.0
            
            # 2. TRACKING BoT-SORT / ByteTrack + ReID
            tracked_tuples = self.tracker.update(
                frame,
                boxes,
                scores,
                cls_ids,
                camera_affine=cam_affine,
                frame_idx=frame_idx,
                is_scene_cut=is_cut,
            )
            
            # Convertir tuplas (track_id, bbox, class_id) a diccionarios
            class_names = {0: 'player', 1: 'ball', 2: 'referee', 3: 'goalkeeper'}
            tracked_objects = []
            for track_id, bbox, class_id in tracked_tuples:
                tracked_objects.append({
                    'track_id': track_id,
                    'bbox': bbox,
                    'class_id': class_id,
                    'class_name': class_names.get(class_id, 'unknown')
                })
            
            # 3. CLASIFICACIÓN DE EQUIPOS
            for obj in tracked_objects:
                if obj['class_name'] in ('player', 'goalkeeper'):
                    bbox_tuple = tuple(map(int, obj['bbox']))
                    self.team_classifier.add_detection(
                        track_id=obj['track_id'],
                        bbox=bbox_tuple,
                        image=frame,
                        class_id=obj['class_id']
                    )
                    obj['team_id'] = self.team_classifier.get_team(obj['track_id'])
                else:
                    obj['team_id'] = -1
            
            # 3.5. PROPAGACIÓN GMC DE CALIBRACIÓN Y DETECCIÓN ADAPTATIVA DE KEYPOINTS
            if is_cut:
                self._last_valid_homography = None
                best_homography_batch = None
                current_keypoints = None
            elif cam_affine is not None:
                if self._last_valid_homography is not None:
                    self._last_valid_homography = compose_homography_with_motion(
                        self._last_valid_homography, cam_affine
                    )
                if best_homography_batch is not None:
                    best_homography_batch = compose_homography_with_motion(
                        best_homography_batch, cam_affine
                    )

            if self.field_calibrator_keypoints is not None:
                try:
                    affine_for_cal = (
                        cam_affine
                        if cam_affine is not None
                        else np.array([[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]], dtype=np.float64)
                    )
                    if is_cut or cam_affine is not None:
                        self.field_calibrator_keypoints.apply_camera_motion(
                            affine_for_cal,
                            is_scene_cut=is_cut,
                            frame_shape=frame.shape[:2],
                            translation_px=cam_shift,
                        )
                except Exception:
                    pass

            should_detect_kp = (
                (frame_idx % keypoint_detection_interval == 0)
                or is_cut
                or (cam_shift > 15.0)
                or (self._last_valid_homography is None and frame_idx % 2 == 0)
            )
            detected_kp_this_frame = False
            if self.use_keypoints and self.keypoints_detector is not None and should_detect_kp:
                try:
                    current_keypoints = self.keypoints_detector.detect_keypoints(frame)
                    detected_kp_this_frame = bool(current_keypoints)
                    # Diagnóstico periódico del filtro de línea blanca
                    if frame_idx > 0 and frame_idx % 900 == 0:
                        s = self.keypoints_detector.white_line_stats
                        total = s['accepted'] + s['rejected']
                        if total > 0:
                            print(f"[Keypoints] frame {frame_idx}: filtro línea blanca "
                                  f"rechaza {s['rejected']}/{total} ({100*s['rejected']/total:.0f}%), "
                                  f"{s['rejected_yellow']} por amarillo, "
                                  f"filtro omitido en {s['filter_skipped_frames']} frames (<4 kp)")
                except Exception as e:
                    if frame_idx % 60 == 0:
                        print(f"[Keypoints] Error frame {frame_idx}: {e}")
                    current_keypoints = None
            
            # Enviar frame anotado periódicamente
            if send_visualization and (i % visualize_interval == 0 or i == len(frames) - 1):
                annotated_frame = self._create_annotated_frame(frame.copy(), tracked_objects, frame_idx, current_keypoints)
                send_visualization(annotated_frame, frame_idx)
            
            # 4. DETECCIÓN DE POSESIÓN (normalizada por escala / distancia a pies)
            ball_owner_team = -1
            ball_owner_id = -1
            ball_bbox = None
            frame_field_positions = {}

            if self.ball_tracker is not None:
                ball_result = self.ball_tracker.update(
                    ball_candidates,
                    frame_idx,
                    frame_shape=frame.shape[:2],
                    camera_affine=cam_affine,
                    is_scene_cut=is_cut,
                )
                if ball_result is not None:
                    ball_bbox = ball_result[0]

            # Fallback: track de balón del ReID tracker
            if ball_bbox is None:
                for obj in tracked_objects:
                    if obj['class_name'] == 'ball':
                        ball_bbox = obj['bbox']
                        break
            
            # Encontrar el jugador cuyos pies estén más cerca del balón (invariante a zoom/resolución)
            if ball_bbox is not None:
                ball_center = np.array([
                    (ball_bbox[0] + ball_bbox[2]) / 2,
                    (ball_bbox[1] + ball_bbox[3]) / 2
                ])
                
                best_norm_dist = float('inf')
                best_dist = float('inf')
                best_player_h = 0.0
                closest_player = None
                
                for obj in tracked_objects:
                    if obj['class_name'] == 'player':
                        bbox = obj['bbox']
                        player_h = max(15.0, float(bbox[3] - bbox[1]))
                        dist = distance_ball_to_player_feet(ball_center, bbox)
                        norm_dist = dist / player_h
                        if norm_dist < best_norm_dist:
                            best_norm_dist = norm_dist
                            best_dist = dist
                            best_player_h = player_h
                            closest_player = obj
                
                if closest_player and best_dist <= max(20.0, 0.65 * best_player_h):
                    ball_owner_team = closest_player.get('team_id', -1)
                    ball_owner_id = closest_player['track_id']
            
            # Guardar estado anterior para detectar cambios
            prev_possession_team = self.possession_tracker.current_possession_team
            prev_possession_player = self.possession_tracker.current_possession_player
            
            # Actualizar posesión (no retorna nada)
            self.possession_tracker.update(
                frame_idx,
                ball_owner_team if ball_owner_team >= 0 else None,
                ball_owner_id if ball_owner_id >= 0 else None
            )
            
            # 4.5. TRACKING ESPACIAL (si está habilitado)
            spatial_info = {}
            if self.enable_spatial_tracking and self.spatial_tracker is not None:
                if self.use_keypoints and self.keypoints_detector is not None and detected_kp_this_frame:
                    try:
                        success = self.field_calibrator_keypoints.estimate_homography(current_keypoints)
                        
                        if frame_idx % 30 == 0 and success:
                            num_detected = len(current_keypoints)
                            num_accumulated = len(self.field_calibrator_keypoints.accumulated_keypoints)
                            info = self.field_calibrator_keypoints.get_calibration_info()
                            print(f"[Calibración] ✓ Frame {frame_idx}: {num_detected} detectados, "
                                  f"{num_accumulated} acumulados, calibrado con {info['num_keypoints']} keypoints "
                                  f"(error={info['reprojection_error']:.2f}px)")
                            
                    except Exception as e:
                        if frame_idx % 60 == 0:
                            print(f"[Calibración] ✗ Frame {frame_idx}: {e}")
                
                # Acumular posiciones proyectadas usando H actual (detectada o propagada por GMC)
                if self.heatmap_accumulator is not None and (detected_kp_this_frame or self._last_valid_homography is not None):
                    try:
                        H = None
                        is_flipped = self._last_valid_is_flipped
                        frame_keypoints = []

                        if detected_kp_this_frame and current_keypoints:
                            frame_keypoints = [
                                {"cls_name": name, "xy": coords, "conf": 0.9}
                                for name, coords in current_keypoints.items()
                            ]
                            H, is_flipped = estimate_homography_with_flip_resolution(
                                frame_keypoints,
                                FIELD_POINTS,
                                min_points=3,
                                conf_threshold=0.3
                            )
                            # Respaldo: intentar con keypoints acumulados (ya warpeados por GMC)
                            if (
                                H is None
                                and self.field_calibrator_keypoints is not None
                                and len(getattr(self.field_calibrator_keypoints, 'accumulated_keypoints', {})) >= 4
                            ):
                                acc_kps = [
                                    {"cls_name": name, "xy": coords, "conf": 0.7}
                                    for name, coords in self.field_calibrator_keypoints.accumulated_keypoints.items()
                                ]
                                H, is_flipped = estimate_homography_with_flip_resolution(
                                    acc_kps,
                                    FIELD_POINTS,
                                    min_points=4,
                                    conf_threshold=0.3
                                )

                            if H is not None:
                                self._last_valid_homography = H
                                self._last_valid_is_flipped = is_flipped
                                num_keypoints_current = len(frame_keypoints)
                                if best_homography_batch is None or num_keypoints_current > best_homography_num_kp:
                                    best_homography_batch = H
                                    best_homography_is_flipped = is_flipped
                                    best_homography_num_kp = num_keypoints_current
                                    best_frame_keypoints = frame_keypoints
                            else:
                                H = self._last_valid_homography
                                is_flipped = self._last_valid_is_flipped
                        else:
                            # Frame intermedio: reutilizar homografía propagada por GMC
                            H = self._last_valid_homography
                            is_flipped = self._last_valid_is_flipped
                        
                        # Acumular posiciones en píxeles por ID (no proyectar aún)
                        for obj in tracked_objects:
                            if obj['class_name'] == 'player':
                                track_id = obj['track_id']
                                raw_team_id = obj.get('team_id', -1)
                                current_poss_team = self.possession_tracker.current_possession_team
                                team_id = raw_team_id if raw_team_id in (0, 1) else (
                                    current_poss_team if current_poss_team in (0, 1) else -1
                                )
                                if team_id not in (0, 1):
                                    continue
                                bbox = obj['bbox']
                                center_x = (bbox[0] + bbox[2]) / 2
                                center_y = (bbox[1] + bbox[3]) / 2
                                # Usar ancla de pies (centro inferior) para proyección al campo.
                                # Reduce el sesgo respecto a keypoints/líneas cuando la cámara tiene perspectiva.
                                foot_x = center_x
                                foot_y = bbox[3]

                                # NEW: Optical flow fallback setup (ONLY IF ENABLED)
                                # Obtener pos fallback de optical flow para jugadores que fueron ocluidos
                                of_fallback = {}
                                of_confidence = 0.0
                                if self.optical_flow_tracker is not None:
                                    of_fallback = self.optical_flow_tracker.update(
                                        frame_rgb=frame,
                                        current_detections_px=[(foot_x, foot_y)],
                                        track_ids=[track_id],
                                        fps=fps
                                    )
                                    of_confidence = self.optical_flow_tracker.get_confidence(track_id)

                                # Proyección robusta por prioridad:
                                # 1) Homografía del frame actual, 2) Mejor homografía del batch,
                                # 3) Triangulación local, 4) Optical flow fallback.
                                field_pos = None
                                confidence = 0.0

                                if H is not None:
                                    try:
                                        proj = project_points(H, np.array([[foot_x, foot_y]], dtype=np.float32))[0]
                                        if not np.isnan(proj).any() and 0 <= proj[0] <= FIELD_LENGTH and 0 <= proj[1] <= FIELD_WIDTH:
                                            is_valid, _ = self.trajectory_validator.validate(track_id, proj, frame_idx)
                                            if is_valid:
                                                field_pos = proj
                                                confidence = 1.0
                                    except Exception:
                                        pass

                                if field_pos is None and best_homography_batch is not None:
                                    try:
                                        proj = project_points(
                                            best_homography_batch,
                                            np.array([[foot_x, foot_y]], dtype=np.float32)
                                        )[0]
                                        if not np.isnan(proj).any() and 0 <= proj[0] <= FIELD_LENGTH and 0 <= proj[1] <= FIELD_WIDTH:
                                            is_valid, _ = self.trajectory_validator.validate(track_id, proj, frame_idx)
                                            if is_valid:
                                                field_pos = proj
                                                confidence = 0.85
                                    except Exception:
                                        pass

                                if field_pos is None and current_keypoints and len(current_keypoints) >= 3:
                                    current_keypoints_list = [
                                        {"cls_name": name, "xy": coords, "conf": 1.0}
                                        for name, coords in current_keypoints.items()
                                    ]
                                    tri_coords = project_points_by_triangulation(
                                        [(foot_x, foot_y)],
                                        current_keypoints_list,
                                        FIELD_POINTS,
                                        is_flipped,
                                        min_references=2,
                                        max_references=4
                                    )
                                    if tri_coords is not None and len(tri_coords) > 0:
                                        proj = tri_coords[0]
                                        if not np.isnan(proj).any() and 0 <= proj[0] <= FIELD_LENGTH and 0 <= proj[1] <= FIELD_WIDTH:
                                            is_valid, _ = self.trajectory_validator.validate(track_id, proj, frame_idx)
                                            if is_valid:
                                                field_pos = proj
                                                confidence = 0.55

                                if field_pos is None and track_id in of_fallback:
                                    of_pos_px = of_fallback[track_id]
                                    scale_px_per_m = 10.0
                                    field_pos = np.array([
                                        of_pos_px[0] / scale_px_per_m,
                                        of_pos_px[1] / scale_px_per_m
                                    ])
                                    confidence = of_confidence * 0.4

                                # Aplicar Kalman smoothing si tenemos posición
                                if self._is_valid_for_heatmap(field_pos):
                                    field_pos = self.position_smoother.smooth(
                                        track_id, field_pos, confidence, is_detected=True
                                    )

                                    # Acumular presencia zonal por equipo para top-zonas UI.
                                    # Esto corrige sesgos del tracker espacial legacy y usa datos proyectados por jugador.
                                    if team_id in (0, 1):
                                        try:
                                            x_m = float(field_pos[0])
                                            y_m = float(field_pos[1])
                                            if 0.0 <= x_m <= FIELD_LENGTH and 0.0 <= y_m <= FIELD_WIDTH:
                                                col = min(2, max(0, int(x_m / (FIELD_LENGTH / 3.0))))
                                                row = min(2, max(0, int(y_m / (FIELD_WIDTH / 3.0))))
                                                zone_idx = col * 3 + row
                                                self.zone_presence_counts[team_id][zone_idx] += 1.0
                                        except Exception:
                                            pass

                                    # Inicializar acumulador para este ID si no existe
                                    if track_id not in player_field_positions_accumulator:
                                        player_field_positions_accumulator[track_id] = {
                                            'team_id': team_id,
                                            'field_positions': []
                                        }

                                    # Acumular posición PROYECTADA (en coordenadas de campo)
                                    player_field_positions_accumulator[track_id]['field_positions'].append(
                                        (field_pos[0], field_pos[1])
                                    )
                                    frame_field_positions[track_id] = (
                                        float(field_pos[0]), float(field_pos[1])
                                    )
                    
                    except Exception as e:
                        if frame_idx % 60 == 0:
                            print(f"[Heatmap] Error frame {frame_idx}: {e}")
                
                # Actualizar tracker espacial
                spatial_state = self.spatial_tracker.update(
                    ball_pos=ball_bbox[:2] if ball_bbox is not None else None,
                    players=tracked_objects,
                    frame=None  # Ya no pasamos frame aquí, calibramos arriba
                )
                
                spatial_info = {
                    'field_position': spatial_state.get('field_position'),
                    'zone_id': spatial_state.get('zone_id', -1),
                    'zone_name': self.spatial_tracker.zone_model.get_zone_name(
                        spatial_state.get('zone_id', -1)
                    ) if spatial_state.get('zone_id', -1) >= 0 else 'unknown',
                    'calibration_valid': spatial_state.get('calibration_valid', False),
                    'position_fallback': spatial_state.get('position_fallback', False)
                }

                # Proyección del balón al campo (predicción / estado estructurado)
                if ball_bbox is not None and self.field_calibrator is not None:
                    try:
                        if self.field_calibrator.has_valid_calibration():
                            bx = (float(ball_bbox[0]) + float(ball_bbox[2])) / 2.0
                            by = float(ball_bbox[3])
                            fp = self.field_calibrator.image_to_field(bx, by)
                            if fp is not None:
                                prediction_ball_field_xy = (float(fp[0]), float(fp[1]))
                                prediction_cal_valid = True
                    except Exception:
                        pass
            
            # Detectar cambio de equipo
            new_possession_team = self.possession_tracker.current_possession_team
            if prev_possession_team is not None and new_possession_team != prev_possession_team:
                events.append({
                    'type': 'possession_change',
                    'frame': frame_idx,
                    'timestamp': frame_idx / fps,
                    'from_team': prev_possession_team,
                    'to_team': new_possession_team,
                    'player_id': ball_owner_id
                })
            
            # Detectar pase (cambio de jugador en el mismo equipo)
            new_possession_player = self.possession_tracker.current_possession_player
            if (prev_possession_player is not None and 
                new_possession_player is not None and
                new_possession_player != prev_possession_player and
                new_possession_team == prev_possession_team):
                events.append({
                    'type': 'pass',
                    'frame': frame_idx,
                    'timestamp': frame_idx / fps,
                    'team': new_possession_team,
                    'from_player': prev_possession_player,
                    'to_player': new_possession_player
                })
            
            # 5. GUARDAR OUTPUTS
            detections_by_frame[frame_idx] = {
                'frame': frame_idx,
                'objects': tracked_objects,
                'ball_owner': ball_owner_id,
                'possession_team': ball_owner_team,
                'spatial_info': spatial_info  # Añadir info espacial
            }
            
            # Guardar posiciones de jugadores (con info espacial si disponible)
            for obj in tracked_objects:
                if obj['class_name'] == 'player':
                    pos_data = {
                        'frame': frame_idx,
                        'timestamp': frame_idx / fps,
                        'player_id': obj['track_id'],
                        'team_id': obj.get('team_id', -1),
                        'bbox': obj['bbox'].tolist(),
                        'position': [(obj['bbox'][0] + obj['bbox'][2]) / 2,
                                   (obj['bbox'][1] + obj['bbox'][3]) / 2]
                    }
                    
                    # Posición de campo proyectada (todos los jugadores con
                    # proyección válida este frame, no solo el poseedor)
                    if obj['track_id'] in frame_field_positions:
                        pos_data['field_position'] = list(frame_field_positions[obj['track_id']])
                    elif (self.enable_spatial_tracking and
                          obj['track_id'] == ball_owner_id and
                          spatial_info.get('field_position') is not None):
                        pos_data['field_position'] = spatial_info['field_position']
                        pos_data['zone_id'] = spatial_info.get('zone_id', -1)
                    
                    player_positions.append(pos_data)
        
        # ====================================================================
        # ACUMULACIÓN DE POSICIONES MEDIAS EN HEATMAP (al final del batch)
        # MÉTODO: Media de posiciones proyectadas frame a frame
        # ====================================================================
        if self.heatmap_accumulator is not None and player_field_positions_accumulator:
            try:
                # Calcular posición media de campo por cada ID (media de posiciones ya proyectadas)
                valid_players = []
                
                for track_id, data in player_field_positions_accumulator.items():
                    field_positions = np.array(data['field_positions'])
                    
                    # Media de posiciones de campo durante el batch
                    avg_x_field = np.mean(field_positions[:, 0])
                    avg_y_field = np.mean(field_positions[:, 1])
                    
                    valid_players.append({
                        'team_id': data['team_id'],
                        'track_id': track_id,
                        'xy': (avg_x_field, avg_y_field),
                        'num_samples': len(field_positions)
                    })
                
                # Acumular en heatmap
                if valid_players:
                    for player in valid_players:
                        # Agregar directamente al grid del heatmap
                        team_id = player['team_id']
                        x_field, y_field = player['xy']
                        
                        # Convertir a índices de grid
                        ix = int(x_field / FIELD_LENGTH * self.heatmap_accumulator.nx)
                        iy = int(y_field / FIELD_WIDTH * self.heatmap_accumulator.ny)
                        
                        # Clipping
                        ix = np.clip(ix, 0, self.heatmap_accumulator.nx - 1)
                        iy = np.clip(iy, 0, self.heatmap_accumulator.ny - 1)

                        # Acumular (total + ventana temporal para heatmaps por franjas)
                        batch_ts = (start_frame_idx + len(frames) / 2.0) / fps if fps > 0 else None
                        self.heatmap_accumulator.add_at(team_id, iy, ix, batch_ts)
                    
                    # Incrementar contador de frames una sola vez por batch
                    self.heatmap_accumulator.num_frames += 1
                    
                    # DEBUG: Imprimir posiciones medias del batch cada 200 frames
                    if start_frame_idx % 200 == 0 and len(valid_players) > 0:
                        print(f"\n{'='*70}")
                        print(f"[Heatmap Debug] Posiciones MEDIAS (proyectadas frame a frame)")
                        print(f"  Frames: {start_frame_idx}-{start_frame_idx + len(frames) - 1}")
                        print(f"{'='*70}")
                        print(f"Sistema de referencia:")
                        print(f"  X = Longitudinal (0-{FIELD_LENGTH}m, línea gol izq→der)")
                        print(f"  Y = Lateral (0-{FIELD_WIDTH}m, banda abajo→arriba)")
                        print(f"  Centro campo = ({FIELD_LENGTH/2:.1f}, {FIELD_WIDTH/2:.1f})m")
                        print(f"\nJugadores válidos: {len(valid_players)}")
                        print(f"{'-'*70}")
                        
                        for player in valid_players:
                            track_id = player['track_id']
                            team_name = f"Team {player['team_id']}"
                            x_field, y_field = player['xy']
                            num_samples = player['num_samples']
                            
                            # Zona aproximada
                            if x_field < FIELD_LENGTH / 3:
                                zone_x = "Defensa"
                            elif x_field < 2 * FIELD_LENGTH / 3:
                                zone_x = "Mediocampo"
                            else:
                                zone_x = "Ataque"
                            
                            if y_field < FIELD_WIDTH / 3:
                                zone_y = "Derecha"
                            elif y_field < 2 * FIELD_WIDTH / 3:
                                zone_y = "Centro"
                            else:
                                zone_y = "Izquierda"
                            
                            print(f"  ID #{track_id} ({team_name}) [Media de {num_samples} frames proyectados]:")
                            print(f"    Campo: X={x_field:.2f}m, Y={y_field:.2f}m")
                            print(f"    Zona: {zone_x} - {zone_y}")
                        
                        print(f"{'='*70}\n")
            
            except Exception as e:
                import traceback
                print(f"[Heatmap] Error proyectando por triangulación: {e}")
                traceback.print_exc()
        
        # Actualizar estado del partido
        end_frame_idx = start_frame_idx + len(frames) - 1
        batch_idx = start_frame_idx // len(frames)
        
        match_state.update_progress(batch_idx, len(frames))
        self.save_modules_state(match_state)
        
        # Calcular estadísticas del chunk
        chunk_stats = {
            'frames_processed': len(frames),
            'detections_count': sum(len(d['objects']) for d in detections_by_frame.values()),
            'events_count': len(events),
            'possession_team': self.possession_tracker.current_possession_team,
            'possession_player': self.possession_tracker.current_possession_player,
        }
        
        # Añadir estadísticas espaciales si están habilitadas
        if self.enable_spatial_tracking and self.spatial_tracker is not None:
            spatial_stats = self.spatial_tracker.get_spatial_statistics()
            zone_stats = self.spatial_tracker.get_zone_statistics()
            zone_names = []
            if getattr(self.spatial_tracker, "zone_model", None) is not None:
                zone_names = self.spatial_tracker.zone_model.get_zone_names()
            
            chunk_stats['spatial'] = {
                'calibration_valid': self.field_calibrator.has_valid_calibration(),
                'possession_by_zone': spatial_stats.get('possession_by_zone', {}),
                'zone_percentages': spatial_stats.get('zone_percentages', {}),
                'zone_partition_type': zone_stats.get('partition_type', 'unknown'),
                'partition_type': zone_stats.get('partition_type', 'unknown'),
                'num_zones': zone_stats.get('num_zones', 0),
                'zone_names': zone_names,
                'zone_stats_source': 'spatial_possession_tracker'
            }

            # Override robusto de top-zonas desde presencia acumulada por equipo (si hay señal).
            team0_sum = float(self.zone_presence_counts[0].sum())
            team1_sum = float(self.zone_presence_counts[1].sum())
            if team0_sum > 0.0 or team1_sum > 0.0:
                pz = {
                    0: self.zone_presence_counts[0].astype(float).tolist(),
                    1: self.zone_presence_counts[1].astype(float).tolist(),
                }
                zp = {
                    0: ((self.zone_presence_counts[0] / team0_sum) * 100.0).tolist() if team0_sum > 0 else [0.0] * 9,
                    1: ((self.zone_presence_counts[1] / team1_sum) * 100.0).tolist() if team1_sum > 0 else [0.0] * 9,
                }
                chunk_stats['spatial']['possession_by_zone'] = pz
                chunk_stats['spatial']['zone_percentages'] = zp
                chunk_stats['spatial']['zone_stats_source'] = 'projected_player_presence'
            
            # No incluir heatmaps en chunk_stats (son muy grandes)
            # Se exportarán al final del análisis
        
        # Generar alertas tácticas
        alerts = []
        if self.alert_system is not None:
            try:
                # Preparar estadísticas de posesión para el sistema de alertas
                possession_stats_for_alerts = {
                    'frames_by_team': self.possession_tracker.total_frames_by_team.copy(),
                    'passes_by_team': self.possession_tracker.passes_by_team.copy(),
                    'current_team': self.possession_tracker.current_possession_team,
                    # Total acumulado de cambios de posesión (nº de segmentos en el timeline)
                    'possession_changes': len(self.possession_tracker.possession_timeline)
                }
                
                # Añadir estadísticas espaciales si están disponibles
                spatial_stats_for_alerts = None
                if self.enable_spatial_tracking and self.spatial_tracker is not None:
                    spatial_stats_for_alerts = {
                        'possession_by_zone': spatial_stats.get('possession_by_zone', {}),
                        'zone_percentages': spatial_stats.get('zone_percentages', {}),
                        'partition_type': zone_stats.get('partition_type', 'unknown'),
                        'num_zones': zone_stats.get('num_zones', 0),
                        'zone_names': zone_names
                    }

                    # Agregar eventos recientes para análisis táctico
                    # Mantener los últimos 10 eventos de pases
                    recent_pass_events = [
                        e for e in events
                        if e.get('type') == 'pass'
                    ][-10:]

                    if recent_pass_events:
                        spatial_stats_for_alerts['recent_events'] = recent_pass_events

                current_period = int((match_state.metadata or {}).get("current_period", 1))
                attack_direction_state = None
                if self.attack_direction_manager is not None:
                    attack_direction_state = self.attack_direction_manager.update_auto(
                        {
                            "period": current_period,
                            "frame_id": end_frame_idx,
                            "team_in_possession": self.possession_tracker.current_possession_team,
                            "ball_x_m": prediction_ball_field_xy[0] if prediction_ball_field_xy else None,
                            "ball_y_m": prediction_ball_field_xy[1] if prediction_ball_field_xy else None,
                        }
                    )

                prediction_context = {
                    "ball_field_xy_m": prediction_ball_field_xy,
                    "calibration_valid": prediction_cal_valid,
                    "possession_timeline": self.possession_tracker.get_possession_timeline(),
                    "attack_direction_state": attack_direction_state,
                }
                if attack_direction_state is not None:
                    chunk_stats["attack_direction"] = attack_direction_state
                
                # Generar alertas (frame_id es el argumento correcto)
                alerts = self.alert_system.analyze_and_generate_alerts(
                    frame_id=end_frame_idx,
                    possession_stats=possession_stats_for_alerts,
                    spatial_stats=spatial_stats_for_alerts,
                    prediction_context=prediction_context,
                )
                
                # Agregar alertas al chunk_stats
                if alerts:
                    chunk_stats['alerts'] = [alert.to_dict() for alert in alerts]
                    print(f"[Alertas] {len(alerts)} alertas generadas en frame {end_frame_idx}")
            except Exception as e:
                import traceback
                print(f"[Alertas] Error generando alertas: {e}")
                traceback.print_exc()
        
        processing_time_ms = (time.time() - start_time) * 1000
        
        # Crear output del chunk
        output = ChunkOutput(
            batch_idx=batch_idx,
            start_frame=start_frame_idx,
            end_frame=end_frame_idx,
            detections_by_frame=detections_by_frame,
            player_positions=player_positions,
            events=events,
            chunk_stats=chunk_stats,
            processing_time_ms=processing_time_ms
        )
        
        return match_state, output


# ============================================================================
# Utilidades para outputs
# ============================================================================

def _convert_numpy_to_json(obj):
    """
    Convierte recursivamente numpy arrays a listas para serialización JSON.
    
    Args:
        obj: Objeto a convertir
        
    Returns:
        Objeto convertido (arrays → listas)
    """
    import numpy as np
    
    if isinstance(obj, np.ndarray):
        return obj.tolist()
    elif isinstance(obj, dict):
        return {k: _convert_numpy_to_json(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [_convert_numpy_to_json(item) for item in obj]
    elif isinstance(obj, (np.integer, np.floating)):
        return obj.item()
    else:
        return obj


def save_chunk_output(match_id: str, output: ChunkOutput, output_dir: str = "outputs_streaming"):
    """
    Guarda los outputs de un chunk a disco.
    
    Args:
        match_id: ID del partido
        output: Outputs del chunk
        output_dir: Directorio base de outputs
    """
    import os
    import json
    
    # Crear directorio del partido
    match_dir = os.path.join(output_dir, match_id)
    os.makedirs(match_dir, exist_ok=True)
    
    # Convertir numpy arrays a listas antes de guardar
    detections_json = _convert_numpy_to_json(output.detections_by_frame)
    positions_json = _convert_numpy_to_json(output.player_positions)
    events_json = _convert_numpy_to_json(output.events)
    
    # Guardar detecciones
    detections_file = os.path.join(match_dir, f"detections_batch_{output.batch_idx:04d}.json")
    with open(detections_file, 'w') as f:
        json.dump(detections_json, f)
    
    # Guardar posiciones
    positions_file = os.path.join(match_dir, f"positions_batch_{output.batch_idx:04d}.json")
    with open(positions_file, 'w') as f:
        json.dump(positions_json, f)
    
    # Guardar eventos
    if output.events:
        events_file = os.path.join(match_dir, f"events_batch_{output.batch_idx:04d}.json")
        with open(events_file, 'w') as f:
            json.dump(events_json, f)
    
    # Guardar estadísticas del chunk
    stats_file = os.path.join(match_dir, f"stats_batch_{output.batch_idx:04d}.json")
    with open(stats_file, 'w') as f:
        json.dump({
            'batch_idx': output.batch_idx,
            'start_frame': output.start_frame,
            'end_frame': output.end_frame,
            'chunk_stats': output.chunk_stats,
            'processing_time_ms': output.processing_time_ms
        }, f, indent=2)


def load_match_outputs(match_id: str, output_dir: str = "outputs_streaming") -> List[ChunkOutput]:
    """
    Carga todos los outputs de un partido.
    
    Returns:
        Lista de ChunkOutputs ordenados por batch_idx
    """
    import os
    import json
    import glob
    
    match_dir = os.path.join(output_dir, match_id)
    if not os.path.exists(match_dir):
        return []
    
    outputs = []
    
    # Encontrar todos los archivos de stats
    stats_files = sorted(glob.glob(os.path.join(match_dir, "stats_batch_*.json")))
    
    for stats_file in stats_files:
        with open(stats_file, 'r') as f:
            stats_data = json.load(f)
        
        batch_idx = stats_data['batch_idx']
        
        # Cargar archivos correspondientes
        detections_file = os.path.join(match_dir, f"detections_batch_{batch_idx:04d}.json")
        positions_file = os.path.join(match_dir, f"positions_batch_{batch_idx:04d}.json")
        events_file = os.path.join(match_dir, f"events_batch_{batch_idx:04d}.json")
        
        with open(detections_file, 'r') as f:
            detections = json.load(f)
        
        with open(positions_file, 'r') as f:
            positions = json.load(f)
        
        events = []
        if os.path.exists(events_file):
            with open(events_file, 'r') as f:
                events = json.load(f)
        
        output = ChunkOutput(
            batch_idx=batch_idx,
            start_frame=stats_data['start_frame'],
            end_frame=stats_data['end_frame'],
            detections_by_frame=detections,
            player_positions=positions,
            events=events,
            chunk_stats=stats_data['chunk_stats'],
            processing_time_ms=stats_data['processing_time_ms']
        )
        
        outputs.append(output)
    
    return outputs


def export_spatial_heatmaps(processor: BatchProcessor, 
                           output_path: str = "heatmaps.npz"):
    """
    Exporta los heatmaps espaciales generados durante el análisis.
    
    Args:
        processor: BatchProcessor con spatial_tracker inicializado
        output_path: Ruta donde guardar los heatmaps
    
    Returns:
        True si se exportaron correctamente, False si no hay datos
    """
    if not processor.enable_spatial_tracking or processor.spatial_tracker is None:
        print("⚠ Tracking espacial no está habilitado")
        return False
    
    # Debug: Estado del TeamClassifier antes de exportar heatmaps
    if processor.team_classifier:
        tc = processor.team_classifier
        print(f"\n[TeamClassifier DEBUG]")
        print(f"  KMeans initialized: {tc.kmeans_initialized}")
        print(f"  Total tracks: {len(tc.track_team)}")
        
        # Contar cuántos jugadores por equipo
        team_counts = {-1: 0, 0: 0, 1: 0}
        for tid, team_id in tc.track_team.items():
            team_counts[team_id] = team_counts.get(team_id, 0) + 1
        
        print(f"  Distribución de equipos:")
        print(f"    Team -1 (referee/unknown): {team_counts.get(-1, 0)} jugadores")
        print(f"    Team 0: {team_counts.get(0, 0)} jugadores")
        print(f"    Team 1: {team_counts.get(1, 0)} jugadores")
        
        if tc.kmeans_initialized:
            print(f"  Cluster centers:")
            for i, center in enumerate(tc.cluster_centers):
                team = tc.cluster_to_team.get(i, -1)
                print(f"    Cluster {i} (Team {team}): {center}")
    
    # Exportar heatmaps del sistema clásico
    heatmap_0 = processor.spatial_tracker.export_heatmap(team_id=0, normalize=True)
    heatmap_1 = processor.spatial_tracker.export_heatmap(team_id=1, normalize=True)
    
    if heatmap_0 is None or heatmap_1 is None:
        print("⚠ No se generaron heatmaps (heatmaps deshabilitados)")
        return False
    
    # Logging para debug
    print(f"[Heatmaps] Team 0: shape={heatmap_0.shape}, sum={heatmap_0.sum():.2f}, max={heatmap_0.max():.2f}")
    print(f"[Heatmaps] Team 1: shape={heatmap_1.shape}, sum={heatmap_1.sum():.2f}, max={heatmap_1.max():.2f}")
    
    # Exportar heatmaps del nuevo sistema con resolución de flip (si está disponible)
    heatmap_flip_0 = None
    heatmap_flip_1 = None
    if hasattr(processor, 'heatmap_accumulator') and processor.heatmap_accumulator is not None:
        heatmap_flip_0 = processor.heatmap_accumulator.get_heatmap(0, normalize='max')
        heatmap_flip_1 = processor.heatmap_accumulator.get_heatmap(1, normalize='max')
        
        print(f"[Heatmaps Flip] Team 0: shape={heatmap_flip_0.shape}, sum={heatmap_flip_0.sum():.2f}, max={heatmap_flip_0.max():.2f}")
        print(f"[Heatmaps Flip] Team 1: shape={heatmap_flip_1.shape}, sum={heatmap_flip_1.sum():.2f}, max={heatmap_flip_1.max():.2f}")
        print(f"[Heatmaps Flip] Frames procesados: {processor.heatmap_accumulator.num_frames}")
    
    # Obtener estadísticas espaciales
    spatial_stats = processor.spatial_tracker.get_spatial_statistics()
    zone_stats = processor.spatial_tracker.get_zone_statistics()
    
    # Guardar en formato NPZ
    save_data = {
        'team_0_heatmap': heatmap_0,
        'team_1_heatmap': heatmap_1,
        'possession_by_zone_team_0': spatial_stats['possession_by_zone'][0],
        'possession_by_zone_team_1': spatial_stats['possession_by_zone'][1],
        'zone_percentages_team_0': spatial_stats['zone_percentages'][0],
        'zone_percentages_team_1': spatial_stats['zone_percentages'][1],
        'metadata': {
            'resolution': processor.spatial_params['heatmap_resolution'],
            'partition_type': zone_stats['partition_type'],
            'num_zones': zone_stats['num_zones'],
            'field_dims': (105.0, 68.0)  # Dimensiones del campo en metros
        }
    }
    
    # Agregar heatmaps con resolución de flip si están disponibles
    if heatmap_flip_0 is not None and heatmap_flip_1 is not None:
        save_data['team_0_heatmap_flip'] = heatmap_flip_0
        save_data['team_1_heatmap_flip'] = heatmap_flip_1
        save_data['heatmap_flip_frames'] = processor.heatmap_accumulator.num_frames

    # Heatmaps por ventanas temporales (para consultas por franjas de minutos)
    if processor.heatmap_accumulator is not None:
        acc = processor.heatmap_accumulator
        windows_0 = acc.get_heatmap_windows(0)
        windows_1 = acc.get_heatmap_windows(1)
        if windows_0 is not None and windows_1 is not None:
            # Igualar longitudes (un equipo puede tener más ventanas)
            t = max(windows_0.shape[0], windows_1.shape[0])
            if windows_0.shape[0] < t:
                pad = np.zeros((t - windows_0.shape[0], acc.ny, acc.nx), dtype=np.float32)
                windows_0 = np.concatenate([windows_0, pad], axis=0)
            if windows_1.shape[0] < t:
                pad = np.zeros((t - windows_1.shape[0], acc.ny, acc.nx), dtype=np.float32)
                windows_1 = np.concatenate([windows_1, pad], axis=0)
            save_data['team_0_heatmap_windows'] = windows_0
            save_data['team_1_heatmap_windows'] = windows_1
            save_data['window_seconds'] = acc.window_seconds
            save_data['num_windows'] = t

    np.savez(output_path, **save_data)
    
    print(f"✓ Heatmaps guardados en: {output_path}")
    return True

