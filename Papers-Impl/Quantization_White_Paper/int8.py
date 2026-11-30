import os

import torch
import torch.nn as nn
import torch.nn.functional as F
from torchvision import datasets

QMIN, QMAX = -128, 127


class SmallCNN(nn.Module):
    def __init__(self):
        super().__init__()
        self.conv1 = nn.Conv2d(1, 16, 3, padding=1)
        self.conv2 = nn.Conv2d(16, 32, 3, padding=1)
        self.fc1 = nn.Linear(32 * 7 * 7, 128)
        self.fc2 = nn.Linear(128, 10)

    def forward(self, x, record=None):
        def see(name, t):
            if record is not None:
                record(name, t)
            return t

        x = see("input", x)
        x = see("conv1", F.relu(self.conv1(x)))
        x = F.max_pool2d(x, 2)
        x = see("conv2", F.relu(self.conv2(x)))
        x = F.max_pool2d(x, 2).flatten(1)
        x = see("fc1", F.relu(self.fc1(x)))
        return self.fc2(x)


def load_mnist(train):
    ds = datasets.MNIST("data", train=train, download=True)
    return ds.data.unsqueeze(1).float() / 255.0, ds.targets


def train(model, x, y, device, epochs=3, batch=128):
    model.to(device).train()
    opt = torch.optim.Adam(model.parameters(), lr=1e-3)
    for epoch in range(epochs):
        total = 0.0
        for idx in torch.randperm(len(x)).split(batch):
            loss = F.cross_entropy(model(x[idx].to(device)), y[idx].to(device))
            opt.zero_grad()
            loss.backward()
            opt.step()
            total += loss.item() * len(idx)
        print(f"epoch {epoch + 1}: loss {total / len(x):.4f}")
    model.cpu().eval()


@torch.no_grad()
def accuracy(predict, x, y, batch=500):
    correct = 0
    for xb, yb in zip(x.split(batch), y.split(batch)):
        correct += (predict(xb).argmax(1) == yb).sum().item()
    return 100.0 * correct / len(y)


@torch.no_grad()
def calibrate(model, x, batch=500):
    """Record the min and max of every activation on calibration data."""
    ranges = {}

    def record(name, t):
        lo, hi = t.min().item(), t.max().item()
        old_lo, old_hi = ranges.get(name, (lo, hi))
        ranges[name] = (min(lo, old_lo), max(hi, old_hi))

    for xb in x.split(batch):
        model(xb, record=record)
    return ranges


def affine_params(lo, hi):
    """Map the real range [lo, hi] onto [-128, 127]. Zero must be exact."""
    lo, hi = min(lo, 0.0), max(hi, 0.0)
    scale = max((hi - lo) / (QMAX - QMIN), 1e-8)
    zero_point = int(round(QMIN - lo / scale))
    return scale, max(QMIN, min(QMAX, zero_point))


def quantize_activation(x, scale, zero_point):
    return torch.clamp(torch.round(x / scale) + zero_point, QMIN, QMAX)


def quantize_weight(w):
    """Symmetric per-channel quantization (channel = dim 0)."""
    max_abs = w.flatten(1).abs().max(dim=1).values
    scale = (max_abs / QMAX).clamp(min=1e-8)
    shape = [-1] + [1] * (w.dim() - 1)
    q = torch.clamp(torch.round(w / scale.view(shape)), -QMAX, QMAX)
    return q.to(torch.int8), scale


@torch.no_grad()
def quantize_model(model, ranges):
    act = {name: affine_params(*r) for name, r in ranges.items()}
    layers = {}
    in_name = "input"
    for name in ["conv1", "conv2", "fc1", "fc2"]:
        layer = getattr(model, name)
        w_q, w_scale = quantize_weight(layer.weight)
        bias_scale = act[in_name][0] * w_scale.double()
        b_q = torch.round(layer.bias.double() / bias_scale).to(torch.int32)
        layers[name] = {"weight": w_q, "weight_scale": w_scale, "bias": b_q}
        in_name = name
    return {"layers": layers, "act": act}


@torch.no_grad()
def int8_forward(qm, x):
    layers, act = qm["layers"], qm["act"]

    def accumulate(name, q, in_name, op):
        in_scale, in_zp = act[in_name]
        p = layers[name]
        acc = op(q - in_zp, p["weight"].double(), p["bias"].double())
        return acc, in_scale * p["weight_scale"].double()

    def hidden(name, q, in_name, op):
        acc, acc_scale = accumulate(name, q, in_name, op)
        out_scale, out_zp = act[name]
        m = (acc_scale / out_scale).view([1, -1] + [1] * (acc.dim() - 2))
        out = torch.round(acc * m) + out_zp
        return out.clamp(out_zp, QMAX)

    def conv(a, w, b):
        return F.conv2d(a, w, b, padding=1)

    q = quantize_activation(x.double(), *act["input"])
    q = F.max_pool2d(hidden("conv1", q, "input", conv), 2)
    q = F.max_pool2d(hidden("conv2", q, "conv1", conv), 2).flatten(1)
    q = hidden("fc1", q, "conv2", F.linear)
    acc, acc_scale = accumulate("fc2", q, "fc1", F.linear)
    return acc * acc_scale


def file_size_kb(obj, path):
    torch.save(obj, path)
    return os.path.getsize(path) / 1024


def main():
    torch.manual_seed(0)
    device = "mps" if torch.backends.mps.is_available() else (
        "cuda" if torch.cuda.is_available() else "cpu")
    print("training on", device)

    x_train, y_train = load_mnist(train=True)
    x_test, y_test = load_mnist(train=False)

    model = SmallCNN()
    train(model, x_train, y_train, device)

    calib = x_train[torch.randperm(len(x_train))[:2000]]
    qm = quantize_model(model, calibrate(model, calib))

    fp_acc = accuracy(model, x_test, y_test)
    q_acc = accuracy(lambda xb: int8_forward(qm, xb), x_test, y_test)
    fp_kb = file_size_kb(model.state_dict(), "model_fp32.pt")
    q_kb = file_size_kb(qm, "model_int8.pt")

    print(f"\n{'model':<8}{'accuracy':>12}{'size (KB)':>12}")
    print(f"{'FP32':<8}{fp_acc:>11.2f}%{fp_kb:>12.1f}")
    print(f"{'INT8':<8}{q_acc:>11.2f}%{q_kb:>12.1f}")
    print(f"\naccuracy change: {q_acc - fp_acc:+.2f} points")
    print(f"compression:     {fp_kb / q_kb:.2f}x smaller")


if __name__ == "__main__":
    main()
