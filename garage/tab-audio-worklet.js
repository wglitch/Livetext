class TabAudioBlocks extends AudioWorkletProcessor {
  constructor() {
    super();
    this.samples = new Float32Array(sampleRate * 30);
    this.offset = 0;
    this.number = 0;
    this.hasSignal = false;
  }

  process(inputs, outputs) {
    const channels = inputs[0];
    const length = outputs[0][0].length;
    for (let frame = 0; frame < length; frame++) {
      let mono = 0;
      for (const channel of channels) mono += channel[frame];
      if (channels.length) mono /= channels.length;
      this.samples[this.offset++] = mono;
      if (Math.abs(mono) > 0.002) this.hasSignal = true;
      if (this.offset === this.samples.length) {
        this.port.postMessage({
          number: this.number++, samples: this.samples, hasSignal: this.hasSignal,
        }, [this.samples.buffer]);
        this.samples = new Float32Array(sampleRate * 30);
        this.offset = 0;
        this.hasSignal = false;
      }
    }
    // Leave the output silent. The shared tab continues to play its own audio.
    return true;
  }
}

registerProcessor('tab-audio-blocks', TabAudioBlocks);
