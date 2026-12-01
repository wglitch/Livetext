"""Conservative music-only detection for the P3 test channel."""
import numpy as np

MODEL_REPO = "litert-community/MediaPipe-AudioClassifier-YAMNet"
WINDOW = 15_600  # 0.975 seconds at 16 kHz.
HOP = 7_800
MUSIC = 132
# AudioSet speech classes. Singing is intentionally excluded.
SPEECH = [0, 1, 2, 3, 5, 12]


class MusicFilter:
    def __init__(self):
        from ai_edge_litert.interpreter import Interpreter
        from huggingface_hub import hf_hub_download

        model = hf_hub_download(MODEL_REPO, "yamnet.tflite")
        self.interpreter = Interpreter(model_path=model, num_threads=2)
        self.interpreter.allocate_tensors()
        self.input = self.interpreter.get_input_details()[0]["index"]
        self.output = self.interpreter.get_output_details()[0]["index"]

    def is_music_only(self, samples):
        if len(samples) < WINDOW:
            return False
        music_windows = 0
        starts = list(range(0, len(samples) - WINDOW + 1, HOP))
        if starts[-1] != len(samples) - WINDOW:
            starts.append(len(samples) - WINDOW)
        for start in starts:
            self.interpreter.set_tensor(self.input, samples[start:start + WINDOW])
            self.interpreter.invoke()
            scores = self.interpreter.get_tensor(self.output)[0]
            if np.max(scores[SPEECH]) >= 0.25:
                return False
            if scores[MUSIC] >= 0.55:
                music_windows += 1
        return music_windows / len(starts) >= 0.9
