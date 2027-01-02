from .release import RELEASE

# The version that the Main Server and Manager show for this node: "BLRC Community Node v1.13" gives "1.13".
__version__ = RELEASE.split(" v", 1)[-1].lower().replace(" ", "-")
