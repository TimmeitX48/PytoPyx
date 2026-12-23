class Point:
    def __init__(self, x: float, y: float):
        self.x: float = x
        self.y: float = y

    def scale(self, k):
        self.x = self.x * k
        self.y = self.y * k

    def norm(self):
        return self.x * self.x + self.y * self.y


class Configurable:
    label = "default"

    def __init__(self):
        self.n = 0
