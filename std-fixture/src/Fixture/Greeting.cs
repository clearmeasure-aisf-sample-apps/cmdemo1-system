namespace Fixture;

/// <summary>The smallest deployable the standard pipeline's self-test builds, tests and packages.</summary>
public static class Greeting
{
    public static string For(string name) => string.IsNullOrWhiteSpace(name) ? "Hello" : $"Hello, {name}";
}
